import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router";
import {
  afterEach,
  beforeEach,
  describe,
  expect,
  it,
  type MockInstance,
  vi,
} from "vitest";
import { ApiError } from "../api/client.ts";
import { MAX_RETENTION_COUNT } from "../api/limits.ts";
import { setAccessToken } from "../auth/tokenStore.ts";
import { ToastProvider } from "../components/Toast.tsx";
import {
  _resetForTesting as resetUploadProgress,
  startUpload,
} from "../components/useUploadProgress.ts";
import { setLanguage, t } from "../i18n/index.ts";
import type { Can } from "../permissions/useCan.ts";
import { apiEnumValues } from "../test/apiEnum.ts";
import { installMockWebSocket, MockWebSocket } from "../test/mockWebSocket.ts";
import { ServerDetailPage } from "./ServerDetailPage.tsx";

const CID = "c1";
const SID = "s1";
const BID = "b9";

const mockApi = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  put: vi.fn(),
  patch: vi.fn(),
  delete: vi.fn(),
}));

const mockPostFormWithProgress = vi.hoisted(() => vi.fn());

vi.mock("../api/client.ts", async () => {
  const actual =
    await vi.importActual<typeof import("../api/client.ts")>(
      "../api/client.ts",
    );
  return {
    ...actual,
    api: mockApi,
    postFormWithProgress: mockPostFormWithProgress,
  };
});

// Only `downloadFile` is stubbed (the other detail-page tabs use it); the real
// `saveUrlAs` runs so the backups download can be asserted on the anchor it
// synthesises.
const mockDownload = vi.hoisted(() => ({ downloadFile: vi.fn() }));
vi.mock("../api/download.ts", async () => {
  const actual =
    await vi.importActual<typeof import("../api/download.ts")>(
      "../api/download.ts",
    );
  return { ...actual, ...mockDownload };
});

let mockCan: Can = () => true;
vi.mock("../permissions/ActiveCommunityProvider.tsx", () => ({
  useActiveCommunity: () => ({
    communityId: CID,
    setCommunityId: vi.fn(),
    communities: [{ id: CID, name: "Sakura" }],
  }),
}));
vi.mock("../permissions/useCan.ts", () => ({
  usePermissions: () => ({ status: "loaded", can: mockCan }),
}));

// The real router (incl. useNavigate) is used: switching to the Backups tab
// drives the URL hash, so navigate must update the location, not no-op.

function server(overrides: Record<string, unknown> = {}) {
  return {
    id: SID,
    community_id: CID,
    name: "survival",
    server_type: "paper",
    mc_edition: "java",
    mc_version: "1.21.6",
    game_port: 25565,
    desired_state: "running",
    observed_state: "running",
    observed_at: null,
    assigned_worker_id: "worker-a",
    config: {},
    ...overrides,
  };
}

function backup(overrides: Record<string, unknown> = {}) {
  return {
    id: BID,
    server_id: SID,
    source: "manual",
    health: "healthy",
    size_bytes: 1610612736,
    created_by: "miura",
    created_at: "2026-06-06T04:00:00Z",
    ...overrides,
  };
}

const STATS = {
  count: 2,
  total_bytes: 1610612736,
  unknown_size_count: 0,
  newest: "2026-06-06T04:00:00Z",
  oldest: "2026-06-04T00:00:00Z",
};

// Route api.get by path: server detail, backups list, statistics, schedules.
// `listError` / `statsError` reject only their own endpoint so the others keep
// resolving — the server detail query must still succeed for the tab to mount.
function routeGet(
  opts: {
    srv?: Record<string, unknown>;
    backups?: Record<string, unknown>[];
    stats?: typeof STATS;
    schedules?: Record<string, unknown>[];
    listError?: unknown;
    statsError?: unknown;
  } = {},
) {
  const srv = server(opts.srv);
  const list = { backups: opts.backups ?? [backup()] };
  const stats = opts.stats ?? STATS;
  mockApi.get.mockImplementation((path: string) => {
    if (path.endsWith("/schedules")) {
      return Promise.resolve(opts.schedules ?? []);
    }
    if (path.endsWith("/backups/statistics")) {
      return opts.statsError !== undefined
        ? Promise.reject(opts.statsError)
        : Promise.resolve(stats);
    }
    if (path.endsWith("/backups")) {
      return opts.listError !== undefined
        ? Promise.reject(opts.listError)
        : Promise.resolve(list);
    }
    return Promise.resolve(srv);
  });
}

function renderPage() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const result = render(
    <MemoryRouter initialEntries={[`/communities/${CID}/servers/${SID}`]}>
      <QueryClientProvider client={queryClient}>
        <ToastProvider>
          <Routes>
            <Route
              path="/communities/:cid/servers/:sid"
              element={<ServerDetailPage />}
            />
          </Routes>
        </ToastProvider>
      </QueryClientProvider>
    </MemoryRouter>,
  );
  return { ...result, queryClient };
}

async function openBackups() {
  const { queryClient } = renderPage();
  await screen.findByText("survival");
  fireEvent.click(
    screen.getByRole("tab", { name: t("serverDetail.tab.backups") }),
  );
  return { queryClient };
}

let restoreWs: () => void;
beforeEach(() => {
  setAccessToken("tok-1");
  mockApi.get.mockReset();
  mockApi.post.mockReset();
  mockApi.put.mockReset();
  mockApi.patch.mockReset();
  mockApi.delete.mockReset();
  mockPostFormWithProgress.mockReset();
  mockDownload.downloadFile.mockReset();
  mockCan = () => true;
  // The detail page opens a per-server events socket; without a mock the events
  // client onDown fires invalidate and refetches mid-test.
  restoreWs = installMockWebSocket();
});

afterEach(() => {
  restoreWs();
  vi.clearAllMocks();
});

describe("ServerBackupsTab stats + table", () => {
  it("renders the stats header and a backup row", async () => {
    routeGet();
    await openBackups();

    // "1.5 GiB" appears for both the total-size stat and the single row.
    expect((await screen.findAllByText("1.5 GiB")).length).toBe(2);
    expect(screen.getByText(t("backups.source.manual"))).toBeInTheDocument();
    // The creator cell carries the full value as a hover title.
    expect(screen.getByText("miura").closest("td")).toHaveAttribute(
      "title",
      "miura",
    );
    // The stats header labels render (count uses "Backups", scoped to the strip).
    expect(screen.getByText(t("backups.stat.totalSize"))).toBeInTheDocument();
    expect(screen.getByText(t("backups.stat.newest"))).toBeInTheDocument();
  });

  it("formats the created-at timestamp and shortens a UUID author (#644)", async () => {
    const authorId = "ad1051a7-1234-5678-9abc-def012345678";
    const createdAt = "2026-06-05T13:46:35.411582Z";
    routeGet({
      backups: [backup({ created_by: authorId, created_at: createdAt })],
    });
    await openBackups();

    // The raw ISO does not leak: rendered via toLocaleString (no "T", no
    // microseconds).
    const formatted = new Date(createdAt).toLocaleString();
    expect(await screen.findByText(formatted)).toBeInTheDocument();
    expect(screen.queryByText(createdAt)).not.toBeInTheDocument();

    // A UUID author is abbreviated, full id in the cell title.
    expect(screen.getByText("ad1051a7").closest("td")).toHaveAttribute(
      "title",
      authorId,
    );
  });

  it("shows the resolved author username with it and the full id in the title (#688)", async () => {
    const authorId = "ad1051a7-1234-5678-9abc-def012345678";
    routeGet({
      backups: [backup({ created_by: authorId, created_by_username: "alice" })],
    });
    await openBackups();

    // The username is shown instead of the shortened id. The cell title holds
    // the username, which a narrow column cuts, and the full id.
    const cell = (await screen.findByText("alice")).closest("td");
    expect(cell).toHaveAttribute("title", `alice\n${authorId}`);
    // The shortened id is not shown when a username resolved.
    expect(screen.queryByText("ad1051a7")).not.toBeInTheDocument();
  });

  it("formats the newest/oldest stat timestamps (#644)", async () => {
    // Empty list so the formatted stat values cannot collide with a row's
    // created-at cell.
    routeGet({ backups: [] });
    await openBackups();

    expect(
      await screen.findByText(new Date(STATS.newest).toLocaleString()),
    ).toBeInTheDocument();
    expect(
      screen.getByText(new Date(STATS.oldest).toLocaleString()),
    ).toBeInTheDocument();
  });

  it("renders an unknown-size row and flags the total as partial", async () => {
    // A legacy NULL-size backup: the row shows "unknown" and the total-size
    // stat is flagged as a partial sum so the figure is not silently misread as
    // full usage.
    routeGet({
      backups: [backup(), backup({ id: "b-old", size_bytes: null })],
      stats: { ...STATS, count: 2, unknown_size_count: 1 },
    });
    await openBackups();

    expect(
      await screen.findByText(t("backups.unknownSize")),
    ).toBeInTheDocument();
    expect(
      screen.getByText(`(${t("backups.stat.totalSizePartial")})`),
    ).toBeInTheDocument();
  });

  it("shows an empty-state row when there are no backups", async () => {
    routeGet({ backups: [], stats: { ...STATS, count: 0, total_bytes: 0 } });
    await openBackups();

    expect(await screen.findByText(t("backups.empty"))).toBeInTheDocument();
  });

  it("names each origin the API defines in Japanese, and an unknown one as sent", async () => {
    const known = apiEnumValues("servers/domain/backup.py", "BackupSource");
    routeGet({
      backups: [...known, "imported"].map((source) =>
        backup({ id: source, source, created_by_username: `user-${source}` }),
      ),
    });
    setLanguage("ja");
    try {
      await openBackups();

      await screen.findByText("user-imported");
      const column = (
        screen
          .getAllByRole("columnheader")
          .find(
            (th) => th.textContent === t("backups.col.source"),
          ) as HTMLTableCellElement
      ).cellIndex;
      const originOf = (source: string) =>
        screen.getByText(`user-${source}`).closest("tr")?.children[column]
          ?.textContent;
      for (const source of known) {
        expect(originOf(source)).toMatch(
          /[\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Han}]/u,
        );
      }
      expect(originOf("imported")).toBe("imported");
    } finally {
      setLanguage("en");
    }
  });
});

describe("ServerBackupsTab condition badge (#745)", () => {
  it("badges a quarantined backup with a warning condition", async () => {
    routeGet({ backups: [backup({ health: "quarantined" })] });
    await openBackups();

    expect(
      await screen.findByText(t("backups.health.quarantined")),
    ).toBeInTheDocument();
  });

  it("badges an unreadable backup apart from a damaged one (#2374)", async () => {
    routeGet({ backups: [backup({ health: "unreadable" })] });
    await openBackups();

    const badge = await screen.findByText(t("backups.health.unreadable"));
    // The hover title carries the remedy, which differs from a damaged world's.
    expect(badge).toHaveAttribute(
      "title",
      `${t("backups.health.unreadableTitle.lead")}\n${t("backups.health.unreadableTitle.recheck")}`,
    );
    expect(
      screen.queryByText(t("backups.health.quarantined")),
    ).not.toBeInTheDocument();
  });

  it("badges an unknown-health backup as unverified", async () => {
    routeGet({ backups: [backup({ health: "unknown" })] });
    await openBackups();

    expect(
      await screen.findByText(t("backups.health.unknown")),
    ).toBeInTheDocument();
  });

  it("shows no condition badge for a healthy backup", async () => {
    routeGet({ backups: [backup({ health: "healthy" })] });
    await openBackups();

    await screen.findByText(t("backups.source.manual"));
    expect(
      screen.queryByText(t("backups.health.quarantined")),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText(t("backups.health.unknown")),
    ).not.toBeInTheDocument();
  });
});

describe("ServerBackupsTab create / upload / download / delete", () => {
  it("creates a backup with a POST to the backups collection", async () => {
    routeGet();
    mockApi.post.mockResolvedValue(backup());
    await openBackups();

    fireEvent.click(
      await screen.findByRole("button", { name: t("backups.create") }),
    );
    await waitFor(() =>
      expect(mockApi.post).toHaveBeenCalledWith(
        `/api/communities/${CID}/servers/${SID}/backups`,
      ),
    );
  });

  // A stop holds its Worker until the final snapshot settles, and the API
  // refuses a manual backup until the release (409 server_assigned): Create is
  // held, with the reason.
  it("holds Create with the reason while a stopped server is still assigned", async () => {
    routeGet({
      srv: {
        observed_state: "stopped",
        desired_state: "stopped",
        assigned_worker_id: "worker-a",
      },
    });
    await openBackups();

    const create = await screen.findByRole("button", {
      name: t("backups.create"),
    });
    expect(create).toBeDisabled();
    expect(create).toHaveAccessibleDescription(t("common.serverAssigned"));
  });

  it.each([
    ["crashed", "backups.error.crashed"],
    ["starting", "backups.error.unsettled"],
  ] as const)(
    "words a create refused server_unsettled for a %s server (#5768)",
    async (observed_state, message) => {
      routeGet({
        srv: {
          observed_state,
          desired_state: "running",
          assigned_worker_id: "worker-a",
        },
      });
      mockApi.post.mockRejectedValue(
        new ApiError(409, { reason: "server_unsettled" }),
      );
      await openBackups();

      fireEvent.click(
        await screen.findByRole("button", { name: t("backups.create") }),
      );

      expect(await screen.findByText(t(message))).toBeInTheDocument();
    },
  );

  it("uploads a chosen file via multipart with progress", async () => {
    routeGet();
    mockPostFormWithProgress.mockResolvedValue(backup());
    await openBackups();

    const input = (await screen.findByLabelText(
      t("backups.upload"),
    )) as HTMLInputElement;
    const file = new File(["x"], "b.tar.gz", { type: "application/gzip" });
    fireEvent.change(input, { target: { files: [file] } });

    await waitFor(() => expect(mockPostFormWithProgress).toHaveBeenCalled());
    const [path, form] = mockPostFormWithProgress.mock.calls[0];
    expect(path).toBe(`/api/communities/${CID}/servers/${SID}/backups/upload`);
    expect(form).toBeInstanceOf(FormData);
    expect((form as FormData).get("file")).toBe(file);
  });

  // The uploads are one shared store, so a server import still pending shows
  // its bar here too. Once its body is sent the API runs the import to its end,
  // so no surface offers Cancel for it.
  it("offers no Cancel on a server import's bar once its body is sent (#4996)", async () => {
    resetUploadProgress();
    routeGet();
    const upload = startUpload("export.zip", 1000);
    await openBackups();
    const cancel = () =>
      screen.queryByRole("button", { name: t("common.cancel") });

    act(() => upload.onProgress(999, 1000));
    expect(await screen.findByRole("progressbar")).toBeInTheDocument();
    expect(cancel()).toBeInTheDocument();

    act(() => upload.onProgress(1000, 1000));
    expect(screen.getByRole("progressbar")).toHaveAttribute(
      "aria-valuenow",
      "100",
    );
    expect(cancel()).toBeNull();

    act(() => upload.end());
  });

  // Once its body is sent the API stores the backup even if the client goes, so
  // an abort would only hide it.
  it("offers Cancel while the body uploads, not once it is all sent (#5009)", async () => {
    resetUploadProgress();
    routeGet();
    let onProgress: (loaded: number, total: number) => void = () => {};
    mockPostFormWithProgress.mockImplementation((_path, _form, progress) => {
      onProgress = progress;
      return new Promise(() => {});
    });
    await openBackups();
    fireEvent.change(await screen.findByLabelText(t("backups.upload")), {
      target: { files: [new File(["x"], "b.tar.gz")] },
    });
    await waitFor(() => expect(mockPostFormWithProgress).toHaveBeenCalled());
    const cancel = () =>
      screen.queryByRole("button", { name: t("common.cancel") });

    act(() => onProgress(999, 1000));
    expect(cancel()).toBeInTheDocument();

    act(() => onProgress(1000, 1000));
    expect(screen.getByRole("progressbar")).toHaveAttribute(
      "aria-valuenow",
      "100",
    );
    expect(cancel()).toBeNull();

    resetUploadProgress();
  });

  describe("download (minted grant, #2314)", () => {
    const GRANT_URL = `/api/communities/${CID}/servers/${SID}/backups/${BID}/download?grant=jwt-1`;
    const clicks: HTMLAnchorElement[] = [];
    let fetchSpy: MockInstance<typeof fetch>;

    /** URLs the page requested itself, rather than handing to the browser. */
    const fetchedUrls = () =>
      fetchSpy.mock.calls.map(([input]) => String(input));

    beforeEach(() => {
      clicks.length = 0;
      // Capture the synthesised anchor click instead of navigating.
      vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(
        function (this: HTMLAnchorElement) {
          clicks.push(this);
        },
      );
      fetchSpy = vi.spyOn(globalThis, "fetch");
    });

    afterEach(() => {
      vi.restoreAllMocks();
    });

    it("mints a grant and saves it under the backup filename", async () => {
      routeGet();
      mockApi.post.mockResolvedValue({
        download_url: GRANT_URL,
        expires_at: "2026-06-06T04:00:30Z",
      });
      await openBackups();

      fireEvent.click(
        await screen.findByRole("button", { name: t("backups.download") }),
      );

      await waitFor(() =>
        expect(mockApi.post).toHaveBeenCalledWith(
          `/api/communities/${CID}/servers/${SID}/backups/${BID}/download-grant`,
        ),
      );
      await waitFor(() => expect(clicks).toHaveLength(1));
      expect(clicks[0].getAttribute("href")).toBe(GRANT_URL);
      expect(clicks[0].download).toBe(`${BID}.tar.gz`);
      // The archive body is never read by the tab: no capped fetch+Blob path,
      // and no request to the grant URL at all — only the browser fetches it.
      expect(mockDownload.downloadFile).not.toHaveBeenCalled();
      expect(fetchedUrls()).not.toContain(GRANT_URL);
      expect(
        fetchedUrls().filter((url) => url.includes("download?grant=")),
      ).toEqual([]);
    });

    it("disables the download button while the mint is in flight", async () => {
      routeGet();
      let settleMint: (grant: { download_url: string }) => void = () => {};
      mockApi.post.mockReturnValue(
        new Promise<{ download_url: string }>((resolve) => {
          settleMint = resolve;
        }),
      );
      await openBackups();

      const button = await screen.findByRole("button", {
        name: t("backups.download"),
      });
      fireEvent.click(button);

      // A second click must not mint a second grant (and save twice).
      await waitFor(() => expect(button).toBeDisabled());
      fireEvent.click(button);
      expect(mockApi.post).toHaveBeenCalledTimes(1);

      settleMint({ download_url: GRANT_URL });
      await waitFor(() => expect(button).toBeEnabled());
      expect(clicks).toHaveLength(1);
    });

    it("routes a mint 403 through the permission glue", async () => {
      routeGet();
      mockApi.post.mockRejectedValue(
        new ApiError(403, { reason: "forbidden", permission: "backup:read" }),
      );
      await openBackups();

      fireEvent.click(
        await screen.findByRole("button", { name: t("backups.download") }),
      );

      expect(
        await screen.findByText(
          t("permissions.deniedNamed", { permission: "backup:read" }),
        ),
      ).toBeInTheDocument();
      expect(clicks).toHaveLength(0);
    });

    // The same stale row as a delete's.
    it("re-reads the list and says so when the backup is gone", async () => {
      routeGet();
      mockApi.post.mockImplementation(() => {
        routeGet({ backups: [] });
        return Promise.reject(new ApiError(404, { reason: "not_found" }));
      });
      await openBackups();

      fireEvent.click(
        await screen.findByRole("button", { name: t("backups.download") }),
      );

      expect(
        (await screen.findByText(t("backups.error.gone"))).closest(".toast"),
      ).not.toBeNull();
      expect(await screen.findByText(t("backups.empty"))).toBeInTheDocument();
      expect(clicks).toHaveLength(0);
    });
  });

  it("deletes after typed confirm with a DELETE to the backup", async () => {
    routeGet();
    mockApi.delete.mockResolvedValue(undefined);
    await openBackups();

    fireEvent.click(
      await screen.findByRole("button", { name: t("backups.delete") }),
    );
    const confirm = screen.getByRole("button", {
      name: t("backups.deleteDialog.confirm"),
    });
    expect(confirm).toBeDisabled();
    fireEvent.change(
      screen.getByPlaceholderText(t("backups.deleteDialog.phrase")),
      { target: { value: "DELETE" } },
    );
    fireEvent.click(confirm);

    await waitFor(() =>
      expect(mockApi.delete).toHaveBeenCalledWith(
        `/api/communities/${CID}/servers/${SID}/backups/${BID}`,
      ),
    );
  });

  // A keep-last prune runs after its PUT answers, so the list can hold a backup
  // the API no longer has.
  it("re-reads the list and says so when the deleted backup is gone", async () => {
    routeGet();
    mockApi.delete.mockImplementation(() => {
      routeGet({ backups: [] });
      return Promise.reject(new ApiError(404, { reason: "not_found" }));
    });
    await openBackups();

    fireEvent.click(
      await screen.findByRole("button", { name: t("backups.delete") }),
    );
    fireEvent.change(
      screen.getByPlaceholderText(t("backups.deleteDialog.phrase")),
      { target: { value: "DELETE" } },
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("backups.deleteDialog.confirm") }),
    );

    expect(
      (await screen.findByText(t("backups.error.gone"))).closest(".toast"),
    ).not.toBeNull();
    expect(await screen.findByText(t("backups.empty"))).toBeInTheDocument();
    expect(
      screen.queryByText(t("backups.error.generic")),
    ).not.toBeInTheDocument();
  });
});

describe("ServerBackupsTab restore (at-rest-only two-step)", () => {
  it("blocks restore while running and offers a stop button", async () => {
    routeGet({ srv: { observed_state: "running" } });
    mockApi.post.mockResolvedValue(undefined);
    await openBackups();

    fireEvent.click(
      await screen.findByRole("button", { name: t("backups.restore") }),
    );
    expect(
      screen.getByText(t("backups.restoreDialog.blocked")),
    ).toBeInTheDocument();
    // No typed-confirm restore offered while running; only a stop button.
    expect(
      screen.queryByRole("button", {
        name: t("backups.restoreDialog.confirm"),
      }),
    ).not.toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", { name: t("backups.restoreDialog.stop") }),
    );
    await waitFor(() =>
      expect(mockApi.post).toHaveBeenCalledWith(
        `/api/communities/${CID}/servers/${SID}/stop`,
      ),
    );
  });

  // The API takes a restore from any server at rest and released, and a server
  // that crashed and was then stopped is one.
  it.each(["stopped", "crashed"])(
    "restores after typed confirm when %s under a stopped intent",
    async (observed) => {
      routeGet({
        srv: {
          observed_state: observed,
          desired_state: "stopped",
          assigned_worker_id: null,
        },
      });
      mockApi.post.mockResolvedValue(undefined);
      await openBackups();

      fireEvent.click(
        await screen.findByRole("button", { name: t("backups.restore") }),
      );
      const confirm = screen.getByRole("button", {
        name: t("backups.restoreDialog.confirm"),
      });
      expect(confirm).toBeDisabled();
      fireEvent.change(
        screen.getByPlaceholderText(t("backups.restoreDialog.phrase")),
        { target: { value: "RESTORE" } },
      );
      fireEvent.click(confirm);

      await waitFor(() =>
        expect(mockApi.post).toHaveBeenCalledWith(
          `/api/communities/${CID}/servers/${SID}/backups/${BID}/restore`,
        ),
      );
    },
  );

  it("gates a quarantined restore behind acknowledgement and sends force=true (#745)", async () => {
    routeGet({
      srv: {
        observed_state: "stopped",
        desired_state: "stopped",
        assigned_worker_id: null,
      },
      backups: [backup({ health: "quarantined" })],
    });
    mockApi.post.mockResolvedValue(undefined);
    await openBackups();

    fireEvent.click(
      await screen.findByRole("button", { name: t("backups.restore") }),
    );
    // The damaged-data warning is shown and the confirm uses the force label.
    expect(
      screen.getByText(t("backups.restoreDialog.damagedWarning")),
    ).toBeInTheDocument();
    const confirm = screen.getByRole("button", {
      name: t("backups.restoreDialog.damagedConfirm"),
    });

    // Typing the phrase alone is not enough — the extra acknowledgement gates it.
    fireEvent.change(
      screen.getByPlaceholderText(t("backups.restoreDialog.phrase")),
      { target: { value: "RESTORE" } },
    );
    expect(confirm).toBeDisabled();

    fireEvent.click(screen.getByRole("checkbox"));
    expect(confirm).not.toBeDisabled();
    fireEvent.click(confirm);

    await waitFor(() =>
      expect(mockApi.post).toHaveBeenCalledWith(
        `/api/communities/${CID}/servers/${SID}/backups/${BID}/restore?force=true`,
      ),
    );
  });

  it("offers no restore for an unreadable backup, even when stopped (#2374)", async () => {
    routeGet({
      srv: {
        observed_state: "stopped",
        desired_state: "stopped",
        assigned_worker_id: null,
      },
      backups: [backup({ health: "unreadable" })],
    });
    await openBackups();

    // The backup cannot be restored, forced or not, so there is no override to
    // offer: the restore action is disabled and says why instead of opening the
    // dialog.
    const restore = await screen.findByRole("button", {
      name: t("backups.restore"),
    });
    expect(restore).toBeDisabled();
    expect(restore).toHaveAttribute(
      "title",
      t("backups.restoreUnavailableUnreadable"),
    );
    fireEvent.click(restore);
    expect(
      screen.queryByPlaceholderText(t("backups.restoreDialog.phrase")),
    ).not.toBeInTheDocument();
  });

  it("restores a healthy backup without force and with no extra acknowledgement", async () => {
    routeGet({
      srv: {
        observed_state: "stopped",
        desired_state: "stopped",
        assigned_worker_id: null,
      },
      backups: [backup({ health: "healthy" })],
    });
    mockApi.post.mockResolvedValue(undefined);
    await openBackups();

    fireEvent.click(
      await screen.findByRole("button", { name: t("backups.restore") }),
    );
    // No damaged warning, no acknowledgement checkbox on a healthy backup.
    expect(
      screen.queryByText(t("backups.restoreDialog.damagedWarning")),
    ).not.toBeInTheDocument();
    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();

    fireEvent.change(
      screen.getByPlaceholderText(t("backups.restoreDialog.phrase")),
      { target: { value: "RESTORE" } },
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("backups.restoreDialog.confirm") }),
    );

    await waitFor(() =>
      expect(mockApi.post).toHaveBeenCalledWith(
        `/api/communities/${CID}/servers/${SID}/backups/${BID}/restore`,
      ),
    );
  });

  it("hides the stop button without server:stop and explains instead", async () => {
    // The one-click stop hits the lifecycle stop endpoint (server:stop); without
    // it the user must ask an operator to stop the server.
    mockCan = (code) => code !== "server:stop";
    routeGet({ srv: { observed_state: "running" } });
    await openBackups();

    fireEvent.click(
      await screen.findByRole("button", { name: t("backups.restore") }),
    );
    expect(
      screen.getByText(t("backups.restoreDialog.blockedNoStop")),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: t("backups.restoreDialog.stop") }),
    ).not.toBeInTheDocument();
  });

  // The stop's failures are a stop's, worded as the header and the dashboard
  // word them, not as a backup's. A held server's offline stop is worded apart.
  it.each([
    {
      name: "busy",
      srv: { observed_state: "running" },
      error: new ApiError(409, { reason: "server_busy" }),
      key: "dashboard.lifecycle.busy",
    },
    {
      name: "unconfirmed",
      srv: { observed_state: "running" },
      error: new ApiError(503, { reason: "worker_unavailable" }),
      key: "dashboard.lifecycle.stopUnconfirmed",
    },
    {
      name: "held, its Worker gone",
      srv: {
        observed_state: "stopping",
        desired_state: "stopped",
        assigned_worker_id: "worker-a",
        final_snapshot_refusal: "busy",
      },
      error: new ApiError(503, {
        reason: "worker_unavailable",
        worker_state: "not_connected",
      }),
      key: "dashboard.lifecycle.stopHeldWorkerOffline",
    },
    {
      name: "final snapshot refused",
      srv: { observed_state: "running" },
      error: new ApiError(409, { reason: "final_snapshot_refused" }),
      key: "dashboard.lifecycle.finalSnapshotRefused",
    },
  ] as const)(
    "surfaces a failed stop from the restore dialog: $name",
    async ({ srv, error, key }) => {
      routeGet({ srv });
      mockApi.post.mockRejectedValue(error);
      await openBackups();

      fireEvent.click(
        await screen.findByRole("button", { name: t("backups.restore") }),
      );
      fireEvent.click(
        screen.getByRole("button", { name: t("backups.restoreDialog.stop") }),
      );

      // A text query reads the message's line breaks as spaces.
      expect(
        await screen.findByText(`survival: ${t(key).replaceAll("\n", " ")}`),
      ).toBeInTheDocument();
    },
  );

  it("names the server when the restore dialog's stop is denied", async () => {
    routeGet({ srv: { observed_state: "running" } });
    mockApi.post.mockRejectedValue(
      new ApiError(403, { reason: "forbidden", permission: "server:stop" }),
    );
    await openBackups();

    fireEvent.click(
      await screen.findByRole("button", { name: t("backups.restore") }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("backups.restoreDialog.stop") }),
    );

    expect(
      await screen.findByText(
        `survival: ${t("permissions.deniedNamed", { permission: "server:stop" })}`,
      ),
    ).toBeInTheDocument();
  });

  // The stop is a lifecycle action, and its toasts name the server as the
  // dashboard's and the header's do.
  it("names the server in the toast of a stop from the restore dialog", async () => {
    routeGet({ srv: { observed_state: "running" } });
    mockApi.post.mockResolvedValue(undefined);
    await openBackups();

    fireEvent.click(
      await screen.findByRole("button", { name: t("backups.restore") }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("backups.restoreDialog.stop") }),
    );

    expect(
      await screen.findByText(
        `survival: ${t("backups.restoreDialog.stopping")}`,
      ),
    ).toBeInTheDocument();
  });

  it("surfaces a 409 server_not_stopped specifically on restore", async () => {
    routeGet({
      srv: {
        observed_state: "stopped",
        desired_state: "stopped",
        assigned_worker_id: null,
      },
    });
    mockApi.post.mockRejectedValue(
      new ApiError(409, { reason: "server_not_stopped" }),
    );
    await openBackups();

    fireEvent.click(
      await screen.findByRole("button", { name: t("backups.restore") }),
    );
    fireEvent.change(
      screen.getByPlaceholderText(t("backups.restoreDialog.phrase")),
      { target: { value: "RESTORE" } },
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("backups.restoreDialog.confirm") }),
    );

    expect(
      (await screen.findByText(t("backups.error.notStopped"))).closest(
        ".toast",
      ),
    ).not.toBeNull();
    // Unlike a 403, the failure keeps the dialog and its typed phrase so the
    // user can retry once the server has stopped.
    expect(
      screen.getByPlaceholderText(t("backups.restoreDialog.phrase")),
    ).toHaveValue("RESTORE");
  });

  // No retry can restore a backup the API no longer has.
  it("closes the dialog and re-reads the list when the backup is gone", async () => {
    const stopped = {
      observed_state: "stopped",
      desired_state: "stopped",
      assigned_worker_id: null,
    };
    routeGet({ srv: stopped });
    mockApi.post.mockImplementation(() => {
      routeGet({ srv: stopped, backups: [] });
      return Promise.reject(new ApiError(404, { reason: "not_found" }));
    });
    await openBackups();

    fireEvent.click(
      await screen.findByRole("button", { name: t("backups.restore") }),
    );
    fireEvent.change(
      screen.getByPlaceholderText(t("backups.restoreDialog.phrase")),
      { target: { value: "RESTORE" } },
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("backups.restoreDialog.confirm") }),
    );

    expect(
      (await screen.findByText(t("backups.error.gone"))).closest(".toast"),
    ).not.toBeNull();
    expect(
      screen.queryByPlaceholderText(t("backups.restoreDialog.phrase")),
    ).not.toBeInTheDocument();
    expect(await screen.findByText(t("backups.empty"))).toBeInTheDocument();
  });

  // The API records a backup unreadable as it refuses one whose archive could
  // not be read or is missing: no retry can restore it, so the dialog closes
  // and the list is read again. One whose server.properties is past 4 MiB says
  // so in its `detail`, which the toast shows under a message that blames no
  // storage.
  it("closes the dialog and re-reads the list when the backup is unreadable", async () => {
    const detail =
      "The backup's server.properties is larger than 4 MiB (4194304 bytes), the largest a server can start with.";
    const stopped = {
      observed_state: "stopped",
      desired_state: "stopped",
      assigned_worker_id: null,
    };
    routeGet({ srv: stopped });
    mockApi.post.mockImplementation(() => {
      routeGet({ srv: stopped, backups: [backup({ health: "unreadable" })] });
      return Promise.reject(
        new ApiError(409, { reason: "backup_unreadable", detail }),
      );
    });
    const listReads = () =>
      mockApi.get.mock.calls.filter((call) =>
        String(call[0]).endsWith("/backups"),
      ).length;
    await openBackups();

    fireEvent.click(
      await screen.findByRole("button", { name: t("backups.restore") }),
    );
    expect(listReads()).toBe(1);
    fireEvent.change(
      screen.getByPlaceholderText(t("backups.restoreDialog.phrase")),
      { target: { value: "RESTORE" } },
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("backups.restoreDialog.confirm") }),
    );

    const message = await screen.findByText(t("backups.error.unrestorable"));
    expect(message.closest(".toast")).not.toBeNull();
    expect(message.closest("[role='alert']")).toContainElement(
      screen.getByText(detail),
    );
    await waitFor(() => expect(listReads()).toBe(2));
    expect(
      screen.queryByPlaceholderText(t("backups.restoreDialog.phrase")),
    ).not.toBeInTheDocument();
    expect(
      await screen.findByText(t("backups.health.unreadable")),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: t("backups.restore") }),
    ).toBeDisabled();
  });

  it.each([
    ["success", null],
    ["refusal", new ApiError(409, { reason: "backup_unreadable" })],
  ])(
    "leaves another backup's restore dialog open at a restore's %s (#5657)",
    async (_name, refusal) => {
      routeGet({
        srv: {
          observed_state: "stopped",
          desired_state: "stopped",
          assigned_worker_id: null,
        },
        backups: [backup(), backup({ id: "b-2" })],
      });
      let answer = () => {};
      mockApi.post.mockReturnValue(
        new Promise<void>((resolve, reject) => {
          answer = () => (refusal === null ? resolve() : reject(refusal));
        }),
      );
      await openBackups();
      const restores = await screen.findAllByRole("button", {
        name: t("backups.restore"),
      });
      const open = (index: number) => {
        fireEvent.click(restores[index]);
        fireEvent.change(
          screen.getByPlaceholderText(t("backups.restoreDialog.phrase")),
          { target: { value: "RESTORE" } },
        );
      };
      open(0);
      fireEvent.click(
        screen.getByRole("button", {
          name: t("backups.restoreDialog.confirm"),
        }),
      );
      await waitFor(() => expect(mockApi.post).toHaveBeenCalled());
      fireEvent.click(screen.getByRole("button", { name: t("common.cancel") }));
      open(1);

      await act(async () => answer());
      await screen.findByText(
        t(refusal === null ? "backups.restored" : "backups.error.unreadable"),
      );
      expect(
        screen.getByPlaceholderText(t("backups.restoreDialog.phrase")),
      ).toHaveValue("RESTORE");
    },
  );

  it("reads the server again after a restore, so the header follows the restored plugins (#5656)", async () => {
    const stopped = {
      observed_state: "stopped",
      desired_state: "stopped",
      assigned_worker_id: null,
    };
    routeGet({
      srv: { ...stopped, bedrock_address: "mc.example", bedrock_port: 19132 },
    });
    mockApi.post.mockImplementation(() => {
      routeGet({ srv: { ...stopped, bedrock_address: null } });
      return Promise.resolve();
    });
    await openBackups();
    expect(screen.getByText(/mc\.example:19132/)).toBeInTheDocument();

    fireEvent.click(
      await screen.findByRole("button", { name: t("backups.restore") }),
    );
    fireEvent.change(
      screen.getByPlaceholderText(t("backups.restoreDialog.phrase")),
      { target: { value: "RESTORE" } },
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("backups.restoreDialog.confirm") }),
    );

    await waitFor(() =>
      expect(screen.queryByText(/mc\.example:19132/)).toBeNull(),
    );
  });

  // The API refuses an unverified backup whose world is corrupt and marks it
  // quarantined, and ?force=true restores it anyway.
  it("re-reads the list and offers the forced restore when the backup is corrupt", async () => {
    const stopped = {
      observed_state: "stopped",
      desired_state: "stopped",
      assigned_worker_id: null,
    };
    routeGet({ srv: stopped, backups: [backup({ health: "unknown" })] });
    mockApi.post
      .mockImplementationOnce(() => {
        routeGet({
          srv: stopped,
          backups: [backup({ health: "quarantined" })],
        });
        return Promise.reject(
          new ApiError(500, { reason: "working_set_corrupt" }),
        );
      })
      .mockResolvedValueOnce(undefined);
    await openBackups();

    fireEvent.click(
      await screen.findByRole("button", { name: t("backups.restore") }),
    );
    fireEvent.change(
      screen.getByPlaceholderText(t("backups.restoreDialog.phrase")),
      { target: { value: "RESTORE" } },
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("backups.restoreDialog.confirm") }),
    );

    expect(
      (await screen.findByText(t("backups.error.restoreCorrupt"))).closest(
        ".toast",
      ),
    ).not.toBeNull();
    expect(
      await screen.findByText(t("backups.health.quarantined")),
    ).toBeInTheDocument();
    expect(
      screen.getByText(t("backups.restoreDialog.damagedWarning")),
    ).toBeInTheDocument();
    const confirm = screen.getByRole("button", {
      name: t("backups.restoreDialog.damagedConfirm"),
    });
    expect(confirm).toBeDisabled();
    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.click(confirm);

    await waitFor(() =>
      expect(mockApi.post).toHaveBeenLastCalledWith(
        `/api/communities/${CID}/servers/${SID}/backups/${BID}/restore?force=true`,
      ),
    );
  });
});

// A stop holds its Worker until the final snapshot settles, and the API refuses
// a restore until the release (409 server_assigned): the server reads stopped,
// so the confirm is held, with the reason.
describe("ServerBackupsTab restore of a stopped server its Worker still holds", () => {
  const held = {
    observed_state: "stopped",
    desired_state: "stopped",
    assigned_worker_id: "worker-a",
  };

  async function openRestoreAndType() {
    await openBackups();
    fireEvent.click(
      await screen.findByRole("button", { name: t("backups.restore") }),
    );
    fireEvent.change(
      screen.getByPlaceholderText(t("backups.restoreDialog.phrase")),
      { target: { value: "RESTORE" } },
    );
    return screen.getByRole("button", {
      name: t("backups.restoreDialog.confirm"),
    });
  }

  it("holds the confirm with the reason", async () => {
    routeGet({ srv: held });
    const confirm = await openRestoreAndType();

    expect(confirm).toBeDisabled();
    expect(confirm).toHaveAccessibleDescription(t("common.serverAssigned"));
  });

  // A refusal hold has no bound, so the reason names the refusal.
  it("names the refusal a held server is held for", async () => {
    routeGet({ srv: { ...held, final_snapshot_refusal: "busy" } });
    const confirm = await openRestoreAndType();

    expect(confirm).toBeDisabled();
    expect(confirm).toHaveAccessibleDescription(t("common.serverHeld.busy"));
  });

  it("frees the confirm on the release frame", async () => {
    routeGet({ srv: held });
    mockApi.post.mockResolvedValue(undefined);
    const confirm = await openRestoreAndType();
    expect(confirm).toBeDisabled();

    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        JSON.stringify({
          stream: "status",
          ts: "t",
          payload: { assigned_worker_id: null },
        }),
      );
    });

    // The frame alone frees it: every REST read still answers worker-a.
    await waitFor(() => expect(confirm).toBeEnabled());
    expect(
      screen.queryByText(t("common.serverAssigned")),
    ).not.toBeInTheDocument();
    fireEvent.click(confirm);
    await waitFor(() =>
      expect(mockApi.post).toHaveBeenCalledWith(
        `/api/communities/${CID}/servers/${SID}/backups/${BID}/restore`,
      ),
    );
  });
});

describe("ServerBackupsTab schedule note", () => {
  it("points a backup:schedule holder at the Schedules surface (#1840)", async () => {
    // Backup cadence is not a field of this tab: it shows a note pointing at
    // Schedules, and never PATCHes a backup_interval_hours key.
    routeGet({ srv: { config: { motd: "hi" } } });
    await openBackups();

    expect(
      await screen.findByText(t("backups.schedule.movedNote")),
    ).toBeInTheDocument();
    expect(mockApi.patch).not.toHaveBeenCalled();
  });

  it("hides the note without backup:schedule", async () => {
    mockCan = (code) => code !== "backup:schedule";
    routeGet();
    await openBackups();

    // Wait for the tab to settle, then assert the note is absent.
    await screen.findByText(t("backups.col.created"));
    expect(
      screen.queryByText(t("backups.schedule.movedNote")),
    ).not.toBeInTheDocument();
  });
});

describe("ServerBackupsTab permission gating", () => {
  it("denies the whole tab without backup:read", async () => {
    mockCan = (code) => code !== "backup:read";
    routeGet();
    await openBackups();

    expect(await screen.findByText(t("backups.noRead"))).toBeInTheDocument();
  });

  it("hides create/upload without backup:create", async () => {
    mockCan = (code) => code !== "backup:create";
    routeGet();
    await openBackups();

    await screen.findByText(t("backups.source.manual"));
    expect(
      screen.queryByRole("button", { name: t("backups.create") }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: t("backups.upload") }),
    ).not.toBeInTheDocument();
  });

  it("hides restore/delete row actions without those permissions", async () => {
    mockCan = (code) => code !== "backup:restore" && code !== "backup:delete";
    routeGet();
    await openBackups();

    const row = (await screen.findByText(t("backups.source.manual"))).closest(
      "tr",
    );
    expect(row).not.toBeNull();
    const cell = within(row as HTMLElement);
    expect(
      cell.queryByRole("button", { name: t("backups.restore") }),
    ).not.toBeInTheDocument();
    expect(
      cell.queryByRole("button", { name: t("backups.delete") }),
    ).not.toBeInTheDocument();
    expect(
      cell.getByRole("button", { name: t("backups.download") }),
    ).toBeInTheDocument();
  });

  // The API runs a backup to its end when the connection is lost, or once a
  // proxy such as the tunnel gives up on it.
  it.each([
    ["create", "a lost connection", new TypeError("x")],
    ["create", "a proxy's 524 page", new ApiError(524, undefined)],
    ["upload", "a lost connection", new ApiError(0, undefined)],
    ["upload", "a proxy's 524 page", new ApiError(524, undefined)],
  ])(
    "says the backup may still be saved when a %s ends in %s (#5751)",
    async (door, _label, error) => {
      routeGet();
      mockApi.post.mockRejectedValue(error);
      failUploadAfter(100, error);
      await openBackups();
      if (door === "create") {
        fireEvent.click(
          await screen.findByRole("button", { name: t("backups.create") }),
        );
      } else {
        await uploadArchive();
      }

      expect(
        await screen.findByText(t("backups.error.saveNoAnswer")),
      ).toBeInTheDocument();
    },
  );

  it("says to try again when an upload is cut off before its whole body is sent (#5751)", async () => {
    routeGet();
    failUploadAfter(10, new ApiError(0, undefined));
    await openBackups();
    await uploadArchive();

    expect(
      await screen.findByText(t("backups.error.generic")),
    ).toBeInTheDocument();
  });

  // Report `loaded` of 100 bytes sent, then fail the upload with `error`.
  function failUploadAfter(loaded: number, error: unknown) {
    mockPostFormWithProgress.mockImplementation(
      (_path, _form, onProgress: (loaded: number, total: number) => void) => {
        onProgress(loaded, 100);
        return Promise.reject(error);
      },
    );
  }

  async function uploadArchive() {
    fireEvent.change(await screen.findByLabelText(t("backups.upload")), {
      target: { files: [new File(["x"], "b.tar.gz")] },
    });
  }

  it("says a reasonless 413 upload was refused before it reached the dashboard (#5752)", async () => {
    // A proxy's body-size refusal carries no problem+json reason.
    routeGet();
    mockPostFormWithProgress.mockRejectedValue(new ApiError(413, undefined));
    await openBackups();

    const input = (await screen.findByLabelText(
      t("backups.upload"),
    )) as HTMLInputElement;
    const file = new File(["x"], "b.tar.gz", { type: "application/gzip" });
    fireEvent.change(input, { target: { files: [file] } });

    expect(
      await screen.findByText(t("common.uploadRefusedByProxy")),
    ).toBeInTheDocument();
  });

  it("names the platform-managed path on a 422 platform_managed_path upload (#2790)", async () => {
    // A member under the root server.properties path is refused before the
    // archive is stored. The generic toast would say nothing about the member.
    routeGet();
    mockPostFormWithProgress.mockRejectedValue(
      new ApiError(422, { reason: "platform_managed_path" }),
    );
    await openBackups();

    const input = (await screen.findByLabelText(
      t("backups.upload"),
    )) as HTMLInputElement;
    const file = new File(["x"], "b.tar.gz", { type: "application/gzip" });
    fireEvent.change(input, { target: { files: [file] } });

    const toast = await screen.findByText(
      t("backups.error.platformManagedPath"),
    );
    // The API refuses two member shapes: a directory member by its own name,
    // and any file member by its parent. An archive carrying only
    // `server.properties/foo.txt` has no directory entry to find, so the
    // message names both and the action.
    expect(toast.textContent).toMatch(/server\.properties directory/);
    expect(toast.textContent).toMatch(/entry under server\.properties\//);
    expect(toast.textContent).toMatch(/upload again/);
    expect(
      screen.queryByText(t("backups.error.generic")),
    ).not.toBeInTheDocument();
  });

  it("shows the API's detail under the invalid-archive message (#3892)", async () => {
    // The 422 names the refused member in its `detail`, which the fixed message
    // cannot, so the toast shows the API's own English words.
    const detail =
      "unsafe member: 'world//level.dat' has an empty or '.' segment";
    routeGet();
    mockPostFormWithProgress.mockRejectedValue(
      new ApiError(422, { reason: "invalid_archive", detail }),
    );
    await openBackups();

    const input = (await screen.findByLabelText(
      t("backups.upload"),
    )) as HTMLInputElement;
    const file = new File(["x"], "b.tar.gz", { type: "application/gzip" });
    fireEvent.change(input, { target: { files: [file] } });

    const message = await screen.findByText(t("backups.error.invalidArchive"));
    const shown = screen.getByText(detail);
    expect(shown).toHaveAttribute("lang", "en");
    expect(message.closest("[role='alert']")).toContainElement(shown);
    expect(
      message.compareDocumentPosition(shown) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).not.toBe(0);
  });

  it("routes a create 403 through the permission glue", async () => {
    routeGet();
    mockApi.post.mockRejectedValue(
      new ApiError(403, { reason: "forbidden", permission: "backup:create" }),
    );
    await openBackups();

    fireEvent.click(
      await screen.findByRole("button", { name: t("backups.create") }),
    );
    expect(
      await screen.findByText(
        t("permissions.deniedNamed", { permission: "backup:create" }),
      ),
    ).toBeInTheDocument();
  });
});

describe("ServerBackupsTab query error surfacing (#2554)", () => {
  it("surfaces a 503 storage_unavailable on the listing with the specific message", async () => {
    // The listing query failing initially must route through the presentation
    // contract so the object-store reason reaches the user, not the generic load
    // message.
    routeGet({
      listError: new ApiError(503, { reason: "storage_unavailable" }),
    });
    await openBackups();

    expect(
      await screen.findByText(t("backups.error.storageUnavailable")),
    ).toBeInTheDocument();
    // Fails if the error is routed back through the generic load path...
    expect(screen.queryByText(t("backups.loadError"))).not.toBeInTheDocument();
    // ...or misattributed to the server host by the bare-503 status mapping.
    expect(
      screen.queryByText(t("backups.error.workerUnavailable")),
    ).not.toBeInTheDocument();
  });

  it("falls back to the load message for an unmapped listing failure", async () => {
    routeGet({ listError: new ApiError(500, { reason: "internal_error" }) });
    await openBackups();

    expect(await screen.findByText(t("backups.loadError"))).toBeInTheDocument();
  });

  it("keeps the listing rendered when statistics alone fails", async () => {
    // Statistics is the secondary query; its 503 must not blank a healthy 200
    // listing. The listing renders and the stats error shows in the stats slot.
    routeGet({
      statsError: new ApiError(503, { reason: "storage_unavailable" }),
    });
    await openBackups();

    expect(
      await screen.findByText(t("backups.source.manual")),
    ).toBeInTheDocument();
    expect(
      screen.getByText(t("backups.error.storageUnavailable")),
    ).toBeInTheDocument();
  });
});

describe("ServerBackupsTab retention editor (#1843)", () => {
  // The first retention PUT (path + init), or undefined if never called.
  function retentionPut(): [string, RequestInit] | undefined {
    return mockApi.put.mock.calls.find((call) =>
      String(call[0]).endsWith("/backups/retention"),
    ) as [string, RequestInit] | undefined;
  }
  function retentionDeleted(): boolean {
    return mockApi.delete.mock.calls.some((call) =>
      String(call[0]).endsWith("/backups/retention"),
    );
  }
  const modeSelect = () =>
    screen.findByLabelText(t("backups.retention.modeLabel"));
  const saveButton = () =>
    screen.getByRole("button", { name: t("backups.retention.save") });

  it("shows the editor for a backup:schedule holder, defaulting to no policy", async () => {
    routeGet();
    await openBackups();

    const mode = (await modeSelect()) as HTMLSelectElement;
    expect(mode.value).toBe("none");
    // No numeric fields until a keep/tiered mode is chosen.
    expect(
      screen.queryByLabelText(t("backups.retention.keepLastLabel")),
    ).not.toBeInTheDocument();
  });

  it("hides the editor without backup:schedule", async () => {
    mockCan = (code) => code !== "backup:schedule";
    routeGet();
    await openBackups();

    await screen.findByText(t("backups.col.created"));
    expect(
      screen.queryByLabelText(t("backups.retention.modeLabel")),
    ).not.toBeInTheDocument();
  });

  it("shows the Damaged and unknown-size line under the hint only for a pruning mode", async () => {
    // Keep-all prunes nothing, so it must not say when Damaged backups are
    // kept; keep-last-N and tiered both show the line the schedule dialog
    // shows too.
    routeGet();
    await openBackups();

    const mode = await modeSelect();
    const line = t("backups.retention.damagedAndUnknownHint");
    expect(screen.getByText(t("backups.retention.hint"))).toBeInTheDocument();
    expect(screen.queryByText(line)).not.toBeInTheDocument();
    fireEvent.change(mode, { target: { value: "keepLast" } });
    expect(screen.getByText(t("backups.retention.hint"))).toBeInTheDocument();
    expect(screen.getByText(line)).toBeInTheDocument();
    fireEvent.change(mode, { target: { value: "tiered" } });
    expect(
      screen.getByText(t("backups.retention.tieredHint")),
    ).toBeInTheDocument();
    expect(screen.getByText(line)).toBeInTheDocument();
  });

  it("sets a keep-last policy via PUT", async () => {
    mockApi.put.mockResolvedValue({ keep_last: 7 });
    routeGet();
    await openBackups();

    fireEvent.change(await modeSelect(), { target: { value: "keepLast" } });
    fireEvent.change(
      screen.getByLabelText(t("backups.retention.keepLastLabel")),
      { target: { value: "7" } },
    );
    fireEvent.click(saveButton());

    await waitFor(() => expect(retentionPut()).toBeDefined());
    const [path, init] = retentionPut() as [string, RequestInit];
    expect(path.endsWith(`/servers/${SID}/backups/retention`)).toBe(true);
    expect(JSON.parse(init.body as string)).toEqual({ keep_last: 7 });
    expect(
      await screen.findByText(t("backups.retention.saved")),
    ).toBeInTheDocument();
  });

  // The API publishes the policy's status frame before it answers the write.
  function announce(policy: unknown) {
    MockWebSocket.last().message(
      JSON.stringify({
        stream: "status",
        ts: "t",
        payload: { backup_retention: policy },
      }),
    );
  }
  // The GETs sent since the last call, by the end of their paths.
  function takeReads(): string[] {
    const paths = mockApi.get.mock.calls.map((call) =>
      String(call[0]).replace(`/api/communities/${CID}/servers/`, ""),
    );
    mockApi.get.mockClear();
    return paths.sort();
  }

  it("refetches only the backups and stats, once each, after a pruning save (#4097)", async () => {
    // The PUT starts a prune that deletes rows server-side; the table and stats
    // must refetch so stale deleted rows don't linger. The status frame carries
    // the policy, so the server is not read again.
    mockApi.put.mockImplementation(() => {
      announce({ keep_last: 1 });
      return Promise.resolve({
        keep_last: 1,
        daily: null,
        weekly: null,
        monthly: null,
      });
    });
    routeGet();
    await openBackups();
    act(() => MockWebSocket.last().open());

    fireEvent.change(await modeSelect(), { target: { value: "keepLast" } });
    fireEvent.change(
      screen.getByLabelText(t("backups.retention.keepLastLabel")),
      { target: { value: "1" } },
    );
    takeReads();
    fireEvent.click(saveButton());

    expect(
      await screen.findByText(t("backups.retention.saved")),
    ).toBeInTheDocument();
    expect(takeReads()).toEqual([
      `${SID}/backups`,
      `${SID}/backups/statistics`,
    ]);
  });

  it("reads nothing again after a clear (#4097)", async () => {
    mockApi.delete.mockImplementation(() => {
      announce(null);
      return Promise.resolve(undefined);
    });
    routeGet({ srv: { backup_retention: { keep_last: 5 } } });
    await openBackups();
    act(() => MockWebSocket.last().open());

    fireEvent.change(await modeSelect(), { target: { value: "none" } });
    takeReads();
    fireEvent.click(saveButton());

    expect(
      await screen.findByText(t("backups.retention.cleared")),
    ).toBeInTheDocument();
    expect(takeReads()).toEqual([]);
  });

  it("sets a tiered policy via PUT (empty tier fields count as 0)", async () => {
    mockApi.put.mockResolvedValue({ daily: 7, weekly: 0, monthly: 6 });
    routeGet();
    await openBackups();

    fireEvent.change(await modeSelect(), { target: { value: "tiered" } });
    fireEvent.change(screen.getByLabelText(t("backups.retention.dailyLabel")), {
      target: { value: "7" },
    });
    fireEvent.change(
      screen.getByLabelText(t("backups.retention.monthlyLabel")),
      {
        target: { value: "6" },
      },
    );
    fireEvent.click(saveButton());

    await waitFor(() => expect(retentionPut()).toBeDefined());
    const [, init] = retentionPut() as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toEqual({
      daily: 7,
      weekly: 0,
      monthly: 6,
    });
  });

  it("prefills an existing keep-last policy", async () => {
    routeGet({ srv: { backup_retention: { keep_last: 5 } } });
    await openBackups();

    const mode = (await modeSelect()) as HTMLSelectElement;
    expect(mode.value).toBe("keepLast");
    expect(
      (
        screen.getByLabelText(
          t("backups.retention.keepLastLabel"),
        ) as HTMLInputElement
      ).value,
    ).toBe("5");
  });

  it("prefills an existing tiered policy", async () => {
    routeGet({
      srv: { backup_retention: { daily: 7, weekly: 0, monthly: 3 } },
    });
    await openBackups();

    const mode = (await modeSelect()) as HTMLSelectElement;
    expect(mode.value).toBe("tiered");
    expect(
      (
        screen.getByLabelText(
          t("backups.retention.monthlyLabel"),
        ) as HTMLInputElement
      ).value,
    ).toBe("3");
  });

  it("edits an existing keep-last policy via PUT", async () => {
    mockApi.put.mockResolvedValue({ keep_last: 9 });
    routeGet({ srv: { backup_retention: { keep_last: 5 } } });
    await openBackups();

    await modeSelect();
    fireEvent.change(
      screen.getByLabelText(t("backups.retention.keepLastLabel")),
      { target: { value: "9" } },
    );
    fireEvent.click(saveButton());

    await waitFor(() => expect(retentionPut()).toBeDefined());
    const [, init] = retentionPut() as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toEqual({ keep_last: 9 });
  });

  it("clears an existing policy via DELETE", async () => {
    mockApi.delete.mockResolvedValue(undefined);
    routeGet({ srv: { backup_retention: { keep_last: 5 } } });
    await openBackups();

    fireEvent.change(await modeSelect(), { target: { value: "none" } });
    fireEvent.click(saveButton());

    await waitFor(() => expect(retentionDeleted()).toBe(true));
    expect(
      await screen.findByText(t("backups.retention.cleared")),
    ).toBeInTheDocument();
  });

  it("rejects an empty keep-last inline without calling the API", async () => {
    routeGet();
    await openBackups();

    fireEvent.change(await modeSelect(), { target: { value: "keepLast" } });
    fireEvent.click(saveButton());

    expect(
      await screen.findByText(
        t("backups.retention.error.keepLast", { max: MAX_RETENTION_COUNT }),
      ),
    ).toBeInTheDocument();
    expect(mockApi.put).not.toHaveBeenCalled();
  });

  it("rejects an all-zero tiered policy inline without calling the API", async () => {
    routeGet();
    await openBackups();

    fireEvent.change(await modeSelect(), { target: { value: "tiered" } });
    // Leave every tier empty (each counts as 0).
    fireEvent.click(saveButton());

    expect(
      await screen.findByText(
        t("backups.retention.error.tiered", { max: MAX_RETENTION_COUNT }),
      ),
    ).toBeInTheDocument();
    expect(mockApi.put).not.toHaveBeenCalled();
  });

  it("rejects a tier over the maximum inline without calling the API (#4519)", async () => {
    routeGet();
    await openBackups();

    fireEvent.change(await modeSelect(), { target: { value: "tiered" } });
    fireEvent.change(
      screen.getByLabelText(t("backups.retention.monthlyLabel")),
      { target: { value: "10001" } },
    );
    fireEvent.click(saveButton());

    expect(
      await screen.findByText(
        t("backups.retention.error.tiered", { max: MAX_RETENTION_COUNT }),
      ),
    ).toBeInTheDocument();
    expect(mockApi.put).not.toHaveBeenCalled();
  });

  it("surfaces a server invalid_retention_policy as an inline error", async () => {
    mockApi.put.mockRejectedValue(
      new ApiError(422, { reason: "invalid_retention_policy" }),
    );
    routeGet();
    await openBackups();

    fireEvent.change(await modeSelect(), { target: { value: "keepLast" } });
    fireEvent.change(
      screen.getByLabelText(t("backups.retention.keepLastLabel")),
      { target: { value: "5" } },
    );
    fireEvent.click(saveButton());

    expect(
      await screen.findByText(t("backups.retention.error.invalid")),
    ).toBeInTheDocument();
  });
});

describe("ServerBackupsTab keep-all retention warning (#4084)", () => {
  // The fields the Schedules tab's row renders.
  function schedule(overrides: Record<string, unknown> = {}) {
    return {
      id: "sch1",
      server_id: SID,
      name: "nightly backup",
      action: "backup",
      enabled: true,
      cron: null,
      interval_seconds: 3600,
      timezone: "UTC",
      next_run_at: null,
      last_run_at: null,
      ...overrides,
    };
  }
  const warning = () =>
    screen.queryByText(t("backups.retention.unboundedWarning"));
  const setBelow = () =>
    screen.queryByText(t("backups.retention.unboundedSetBelow"));
  // No retention policy, and an enabled backup schedule.
  const KEEP_ALL = {
    backup_retention: null,
    has_enabled_backup_schedule: true,
  };

  // Re-route the reads and refetch every query, as a later visit would.
  async function reload(
    queryClient: QueryClient,
    opts: Parameters<typeof routeGet>[0],
  ) {
    routeGet(opts);
    await act(() => queryClient.invalidateQueries());
  }

  it("warns only while an enabled backup schedule runs with no retention", async () => {
    routeGet({ srv: KEEP_ALL });
    const { queryClient } = await openBackups();
    expect(
      await screen.findByText(t("backups.retention.unboundedWarning")),
    ).toBeInTheDocument();

    // No enabled backup schedule takes backups.
    await reload(queryClient, {
      srv: { ...KEEP_ALL, has_enabled_backup_schedule: false },
    });
    await waitFor(() => expect(warning()).not.toBeInTheDocument());

    // A retention policy bounds what an enabled one keeps.
    await reload(queryClient, { srv: KEEP_ALL });
    expect(
      await screen.findByText(t("backups.retention.unboundedWarning")),
    ).toBeInTheDocument();
    await reload(queryClient, {
      srv: { ...KEEP_ALL, backup_retention: { keep_last: 7 } },
    });
    await waitFor(() => expect(warning()).not.toBeInTheDocument());
  });

  it("points a member who can set retention at the editor below", async () => {
    routeGet({ srv: KEEP_ALL, schedules: [schedule()] });
    await openBackups();

    expect(
      await screen.findByText(t("backups.retention.unboundedWarning")),
    ).toBeInTheDocument();
    expect(setBelow()).toBeInTheDocument();
  });

  it("follows a policy another session writes, from its status frame (#4169)", async () => {
    // Every REST read answers no policy, so the frames alone move the warning
    // and the editor.
    routeGet({ srv: KEEP_ALL, schedules: [schedule()] });
    await openBackups();
    expect(
      await screen.findByText(t("backups.retention.unboundedWarning")),
    ).toBeInTheDocument();
    const retentionFrame = (policy: unknown) =>
      JSON.stringify({
        stream: "status",
        ts: "t",
        payload: { backup_retention: policy },
      });
    const mode = () =>
      screen.getByLabelText(
        t("backups.retention.modeLabel"),
      ) as HTMLSelectElement;

    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(retentionFrame({ keep_last: 7 }));
    });

    await waitFor(() => expect(warning()).not.toBeInTheDocument());
    expect(mode().value).toBe("keepLast");
    expect(
      (
        screen.getByLabelText(
          t("backups.retention.keepLastLabel"),
        ) as HTMLInputElement
      ).value,
    ).toBe("7");

    act(() => {
      MockWebSocket.last().message(retentionFrame(null));
    });

    await waitFor(() => expect(warning()).toBeInTheDocument());
    expect(mode().value).toBe("none");
  });

  it("still warns a member who cannot set retention, without the pointer", async () => {
    mockCan = (code) => code !== "backup:schedule";
    routeGet({ srv: KEEP_ALL, schedules: [schedule()] });
    await openBackups();

    expect(
      await screen.findByText(t("backups.retention.unboundedWarning")),
    ).toBeInTheDocument();
    expect(setBelow()).not.toBeInTheDocument();
    expect(
      screen.queryByLabelText(t("backups.retention.modeLabel")),
    ).not.toBeInTheDocument();
  });

  it("is the tab the Schedules tab's warning links to", async () => {
    routeGet({ srv: KEEP_ALL, schedules: [schedule()] });
    renderPage();
    await screen.findByText("survival");
    fireEvent.click(
      screen.getByRole("tab", { name: t("serverDetail.tab.schedules") }),
    );
    fireEvent.click(
      await screen.findByRole("link", {
        name: t("schedules.retentionWarning.link"),
      }),
    );

    expect(
      screen.getByRole("tab", { name: t("serverDetail.tab.backups") }),
    ).toHaveAttribute("aria-selected", "true");
    expect(
      await screen.findByLabelText(t("backups.retention.modeLabel")),
    ).toBeInTheDocument();
  });

  it("warns a member without schedule:read, from the server read (#4167)", async () => {
    mockCan = (code) => code !== "schedule:read";
    routeGet({ srv: KEEP_ALL, schedules: [schedule()] });
    await openBackups();

    expect(
      await screen.findByText(t("backups.retention.unboundedWarning")),
    ).toBeInTheDocument();
    expect(
      mockApi.get.mock.calls.some((call) =>
        (call[0] as string).endsWith("/schedules"),
      ),
    ).toBe(false);
  });

  // The Schedules tab's create dialog sets the policy; the server read that
  // follows is what clears the warning. The fixture flips inside the PUT, so
  // the dialog's own read before the PUT still finds no policy.
  async function createWithDefaultRetention(onPut: () => Promise<unknown>) {
    routeGet({ srv: KEEP_ALL, schedules: [schedule()] });
    mockApi.post.mockImplementation((path: string) =>
      Promise.resolve(
        path.includes("/preview")
          ? { next_runs: [] }
          : schedule({ id: "sch2", name: "hourly backup" }),
      ),
    );
    mockApi.put.mockImplementation(() => {
      routeGet({
        srv: { ...KEEP_ALL, backup_retention: { keep_last: 7 } },
        schedules: [
          schedule(),
          schedule({ id: "sch2", name: "hourly backup" }),
        ],
      });
      return onPut();
    });
    renderPage();
    await screen.findByText("survival");
    fireEvent.click(
      screen.getByRole("tab", { name: t("serverDetail.tab.schedules") }),
    );
    expect(
      await screen.findByText(t("backups.retention.unboundedWarning")),
    ).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", { name: t("schedules.create") }),
    );
    fireEvent.change(screen.getByLabelText(t("schedules.dialog.nameLabel")), {
      target: { value: "hourly backup" },
    });
    fireEvent.change(screen.getByLabelText(t("schedules.dialog.actionLabel")), {
      target: { value: "backup" },
    });
    const create = screen.getByRole("button", {
      name: t("schedules.dialog.create"),
    });
    // The fixture's one manual backup leaves nothing to prune, so no
    // confirmation is asked for once the list is read.
    await waitFor(() => expect(create).toBeEnabled());
    fireEvent.click(create);
  }

  it("clears the Schedules tab's warning once its create step sets the policy", async () => {
    await createWithDefaultRetention(() => Promise.resolve({ keep_last: 7 }));

    expect(await screen.findByText("hourly backup")).toBeInTheDocument();
    await waitFor(() => expect(warning()).not.toBeInTheDocument());
    expect(mockApi.put).toHaveBeenCalledTimes(1);
  });

  it("clears the warning when a retention write that reported failure had landed", async () => {
    // The response was lost after the API stored the policy.
    await createWithDefaultRetention(() =>
      Promise.reject(new TypeError("Failed to fetch")),
    );

    expect(
      await screen.findByText(t("schedules.error.retentionNotSet")),
    ).toBeInTheDocument();
    await waitFor(() => expect(warning()).not.toBeInTheDocument());
    expect(mockApi.put).toHaveBeenCalledTimes(1);
  });
});
