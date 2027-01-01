// @vitest-environment jsdom
// Pinned to jsdom: the drag-and-drop tests rely on jsdom's DataTransfer /
// DataTransferItem / webkitGetAsEntry behavior, which happy-dom implements
// differently, so drop handlers never fire.
import {
  focusManager,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { type AsyncZippable, unzipSync, zip } from "fflate";
import type { ComponentProps } from "react";
import { Route, Routes } from "react-router";
import {
  afterEach,
  beforeEach,
  describe,
  expect,
  it,
  type MockInstance,
  vi,
} from "vitest";
import { ApiError, type UploadProgress } from "../api/client.ts";
import { DownloadTooLargeError } from "../api/download.ts";
import { MAX_EDIT_BYTES } from "../api/limits.ts";
import type { components } from "../api/schema.ts";
import { hardLogout, signIn } from "../auth/session.ts";
import { setAccessToken } from "../auth/tokenStore.ts";
import { ToastProvider } from "../components/Toast.tsx";
import { _resetForTesting as resetUploadProgress } from "../components/useUploadProgress.ts";
import { humanizeBytes } from "../format.ts";
import { en } from "../i18n/en.ts";
import { setLanguage, t } from "../i18n/index.ts";
import { ja } from "../i18n/ja.ts";
import type { Can } from "../permissions/useCan.ts";
import { createQueryClient } from "../queryClient.ts";
import { installMockWebSocket, MockWebSocket } from "../test/mockWebSocket.ts";
import { BrowserDataRouter, MemoryDataRouter } from "../test/routers.tsx";
import { MAX_DIFF_EDIT_LENGTH } from "./fileDiff.ts";
import { encodeUtf8Base64 } from "./fileText.ts";
import { ServerDetailPage } from "./ServerDetailPage.tsx";
import { ServerFilesTab, versionDate } from "./ServerFilesTab.tsx";
import { serverKey } from "./serverKey.ts";
import { clearStoredFiles } from "./storedFiles.ts";

const CID = "c1";
const SID = "s1";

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

const mockDownload = vi.hoisted(() => ({
  downloadFile: vi.fn(),
  fetchFileBlob: vi.fn(),
}));
// Keep the real module (isAbortError, DownloadTooLargeError, the size cap)
// and stub only the two network entry points.
vi.mock("../api/download.ts", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/download.ts")>()),
  ...mockDownload,
}));

// The real compression, wrapped so that a test can hold it.
vi.mock("fflate", async (importOriginal) => {
  const actual = await importOriginal<typeof import("fflate")>();
  return { ...actual, zip: vi.fn(actual.zip) };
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

// The router is the real one: switching to the Files tab drives the URL hash,
// so navigate must update the location.

const FILES_BASE = `/api/communities/${CID}/servers/${SID}/files`;

function server(overrides: Record<string, unknown> = {}) {
  return {
    id: SID,
    community_id: CID,
    name: "survival",
    server_type: "paper",
    mc_edition: "java",
    mc_version: "1.21.6",
    game_port: 25565,
    desired_state: "stopped",
    observed_state: "stopped",
    observed_at: null,
    assigned_worker_id: null,
    config: {},
    ...overrides,
  };
}

type DirEntryKind = components["schemas"]["FileEntryKind"];

function listing(
  entries: { name: string; kind: DirEntryKind; size?: number }[],
  truncated = false,
) {
  return {
    path: "",
    truncated,
    entries: entries.map((e) => ({ size: 0, ...e })),
  };
}

// Route the mocked `api.get` by URL: server detail vs file list vs file content.
function routeGet(handlers: {
  detail?: unknown;
  list?: unknown;
  content?: unknown;
}) {
  mockApi.get.mockImplementation((path: string) => {
    if (path.includes("/files?path=") && !path.includes("list=")) {
      return Promise.resolve(handlers.content);
    }
    if (path.includes("/files?path=")) {
      return Promise.resolve(handlers.list);
    }
    return Promise.resolve(handlers.detail);
  });
}

function renderPage(
  entry = `/communities/${CID}/servers/${SID}`,
  queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  }),
) {
  const result = render(
    <MemoryDataRouter initialEntries={[entry]}>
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
    </MemoryDataRouter>,
  );
  return { ...result, queryClient };
}

// Render the page under the window's own history, as main.tsx does, so a test
// can press the browser's Back and Forward (window.history). `searches` are the
// query and hash of its history entries, the page shown last.
function renderPageInBrowser(...searches: string[]) {
  const url = `/communities/${CID}/servers/${SID}`;
  window.history.replaceState(null, "", url + (searches[0] ?? ""));
  for (const search of searches.slice(1)) {
    window.history.pushState(null, "", url + search);
  }
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <BrowserDataRouter>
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
    </BrowserDataRouter>,
  );
}

// Press the browser's Back (-1) or Forward (1). Inside act, so the router's
// location and the tab's answer to it have rendered when this returns.
async function browserGo(delta: number) {
  await act(async () => {
    const popped = new Promise((resolve) =>
      window.addEventListener("popstate", resolve, { once: true }),
    );
    window.history.go(delta);
    await popped;
  });
}

function urlParam(name: string) {
  return new URLSearchParams(window.location.search).get(name);
}

const fileViewer = () => document.querySelector(".file-viewer");

async function openFiles() {
  await screen.findByText("survival");
  fireEvent.click(
    screen.getByRole("tab", { name: t("serverDetail.tab.files") }),
  );
}

// Put a server detail in the page, as a status frame does, and let it render.
function showDetail(queryClient: QueryClient, detail: unknown) {
  return act(async () => {
    queryClient.setQueryData(serverKey(CID, SID), detail);
    await new Promise((resolve) => setTimeout(resolve, 5));
  });
}

// Open the Files tab on a running server, then stop it into a hold: at rest but
// still assigned. The tab keeps the listing it read, and the stop control shows
// beside it.
async function openFilesThenHold(entries: Parameters<typeof listing>[0]) {
  const list = listing(entries);
  const held = server({ assigned_worker_id: "w1" });
  routeGet({
    detail: { ...held, desired_state: "running", observed_state: "running" },
    list,
  });
  const { queryClient } = renderPage();
  await openFiles();
  await screen.findByRole("checkbox", { name: entries[0]?.name });
  routeGet({ detail: held, list });
  await showDetail(queryClient, held);
}

// Render ServerFilesTab on its own so a test can pass the bulk download's cap,
// which ServerDetailPage never does.
function renderFilesTab(
  overrides: Partial<ComponentProps<typeof ServerFilesTab>> = {},
) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <MemoryDataRouter initialEntries={[`/communities/${CID}/servers/${SID}`]}>
      <QueryClientProvider client={queryClient}>
        <ToastProvider>
          <ServerFilesTab
            server={
              server() as unknown as ComponentProps<
                typeof ServerFilesTab
              >["server"]
            }
            communityId={CID}
            can={() => true}
            {...overrides}
          />
        </ToastProvider>
      </QueryClientProvider>
    </MemoryDataRouter>,
  );
}

// Install the mock socket in every describe that renders the detail page: the
// events client opens a WebSocket, and one that closes invalidates and
// refetches out from under the test.
let restoreWs: () => void;
beforeEach(() => {
  resetUploadProgress();
  clearStoredFiles();
  // Vitest's object-URL adapter relies on jsdom Blob internals that changed in
  // jsdom 30.1. These tests inspect ZIP bytes without browser downloads.
  vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:fake");
  vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
  restoreWs = installMockWebSocket();
  setAccessToken("tok-1");
  mockApi.get.mockReset();
  mockApi.post.mockReset();
  mockApi.put.mockReset();
  mockApi.patch.mockReset();
  mockApi.delete.mockReset();
  mockPostFormWithProgress.mockReset();
  mockDownload.downloadFile.mockReset();
  mockDownload.downloadFile.mockResolvedValue(undefined);
  mockDownload.fetchFileBlob.mockReset();
  mockDownload.fetchFileBlob.mockResolvedValue(new Blob(["test"]));
  mockCan = () => true;
});
afterEach(() => {
  restoreWs();
  vi.restoreAllMocks();
  vi.clearAllMocks();
});

describe("ServerFilesTab listing", () => {
  it("lists the working-set root directory", async () => {
    routeGet({
      detail: server(),
      list: listing([
        { name: "world", kind: "directory" },
        { name: "server.properties", kind: "file" },
      ]),
    });
    renderPage();
    await openFiles();

    expect(await screen.findByText(/world/)).toBeInTheDocument();
    expect(screen.getByText(/server\.properties/)).toBeInTheDocument();
    await waitFor(() =>
      expect(mockApi.get).toHaveBeenCalledWith(
        `${FILES_BASE}?path=&list=true`,
        { signal: expect.any(AbortSignal) },
      ),
    );
  });

  it("shows a symlink and a special file with their kind and offers neither to open", async () => {
    routeGet({
      detail: server(),
      list: listing([
        { name: "server.properties", kind: "file" },
        { name: "alias.yml", kind: "symlink" },
        { name: "pipe", kind: "other" },
      ]),
    });
    renderPage();
    await openFiles();

    const link = await screen.findByText(/alias\.yml/);
    const pipe = screen.getByText(/pipe/);
    expect(link).toHaveTextContent(t("files.kind.symlink"));
    expect(pipe).toHaveTextContent(t("files.kind.other"));
    expect(link.closest("button")).toBeNull();
    expect(pipe.closest("button")).toBeNull();
    expect(
      screen.getByText(/server\.properties/).closest("button.file-name"),
    ).not.toBeNull();

    fireEvent.contextMenu(link);
    const menu = await screen.findByRole("menu");
    expect(
      within(menu).queryByRole("menuitem", {
        name: t("files.contextMenu.open"),
      }),
    ).toBeNull();
    expect(
      within(menu).queryByRole("menuitem", {
        name: t("files.contextMenu.download"),
      }),
    ).toBeNull();
    expect(
      within(menu).queryByRole("menuitem", {
        name: t("files.contextMenu.copy"),
      }),
    ).toBeNull();
  });

  it("opens no context menu on a special row of a running server (#3396)", async () => {
    routeGet({
      detail: server({ observed_state: "running", desired_state: "running" }),
      list: listing([
        { name: "server.properties", kind: "file" },
        { name: "alias.yml", kind: "symlink" },
        { name: "pipe", kind: "other" },
      ]),
    });
    renderPage();
    await openFiles();

    // Every item a special row could offer is at-rest only or needs a readable
    // entry, so the menu would be an empty frame.
    fireEvent.contextMenu(await screen.findByText(/alias\.yml/));
    expect(screen.queryByRole("menu")).toBeNull();
    fireEvent.contextMenu(screen.getByText(/pipe/));
    expect(screen.queryByRole("menu")).toBeNull();

    // A readable row still has items to offer.
    fireEvent.contextMenu(screen.getByText(/server\.properties/));
    expect(
      within(screen.getByRole("menu")).getByRole("menuitem", {
        name: t("files.contextMenu.open"),
      }),
    ).toBeInTheDocument();
  });

  it("offers no context-menu download on a running server (#3396)", async () => {
    routeGet({
      detail: server({ observed_state: "running", desired_state: "running" }),
      list: listing([
        { name: "world", kind: "directory" },
        { name: "server.properties", kind: "file" },
      ]),
    });
    renderPage();
    await openFiles();

    // The download API is at-rest only: a running server answers 409.
    const itemNames = () =>
      within(screen.getByRole("menu"))
        .getAllByRole("menuitem")
        .map((item) => item.textContent);

    fireEvent.contextMenu(await screen.findByText(/world/));
    expect(itemNames()).toEqual([t("files.contextMenu.open")]);
    fireEvent.keyDown(document, { key: "Escape" });

    fireEvent.contextMenu(screen.getByText(/server\.properties/));
    expect(itemNames()).toEqual([
      t("files.contextMenu.open"),
      t("files.contextMenu.copy"),
    ]);
  });

  it("opens no context menu on empty space without anything to offer (#3396)", async () => {
    mockCan = (code) => code !== "file:edit";
    routeGet({
      detail: server(),
      list: listing([{ name: "server.properties", kind: "file" }]),
    });
    renderPage();
    await openFiles();
    await screen.findByText(/server\.properties/);

    fireEvent.contextMenu(document.querySelector(".file-list") as HTMLElement);
    expect(screen.queryByRole("menu")).toBeNull();
  });

  it("exposes the full file name via title on the truncating name cell", async () => {
    const longName = "a-very-long-file-name-that-the-ellipsis-truncates.txt";
    routeGet({
      detail: server(),
      list: listing([{ name: longName, kind: "file" }]),
    });
    renderPage();
    await openFiles();

    const cell = await screen.findByText(new RegExp(longName));
    expect(cell.closest("button.file-name")).toHaveAttribute("title", longName);
  });

  it("shows the truncated notice when the listing was clipped", async () => {
    routeGet({
      detail: server(),
      list: listing([{ name: "a", kind: "file" }], true),
    });
    renderPage();
    await openFiles();

    expect(await screen.findByText(t("files.truncated"))).toBeInTheDocument();
  });

  it("names the storage outage when the listing answers 503 storage_unavailable (#3323)", async () => {
    mockApi.get.mockImplementation((path: string) =>
      path.includes("/files?path=")
        ? Promise.reject(new ApiError(503, { reason: "storage_unavailable" }))
        : Promise.resolve(server()),
    );
    renderPage();
    await openFiles();

    expect(
      await screen.findByText(t("files.error.storageUnavailable")),
    ).toBeInTheDocument();
    expect(screen.queryByText(t("files.listError"))).not.toBeInTheDocument();
  });

  it("keeps the generic list message for any other listing failure", async () => {
    mockApi.get.mockImplementation((path: string) =>
      path.includes("/files?path=")
        ? Promise.reject(new ApiError(500, { reason: "internal_error" }))
        : Promise.resolve(server()),
    );
    renderPage();
    await openFiles();

    expect(await screen.findByText(t("files.listError"))).toBeInTheDocument();
  });

  it("navigates into a directory and re-lists with the child path", async () => {
    mockApi.get.mockImplementation((path: string) => {
      if (path.includes("path=world")) {
        return Promise.resolve(listing([{ name: "level.dat", kind: "file" }]));
      }
      if (path.includes("/files?path=")) {
        return Promise.resolve(listing([{ name: "world", kind: "directory" }]));
      }
      return Promise.resolve(server());
    });
    renderPage();
    await openFiles();

    fireEvent.click(await screen.findByText(/world/));
    await waitFor(() =>
      expect(mockApi.get).toHaveBeenCalledWith(
        `${FILES_BASE}?path=world&list=true`,
        { signal: expect.any(AbortSignal) },
      ),
    );
  });
});

describe("ServerFilesTab viewer / editor", () => {
  it("opens a text file in an editor and round-trips a unicode save (base64 PUT)", async () => {
    const original = "motd=ようこそ 🐉\n";
    routeGet({
      detail: server(),
      list: listing([{ name: "server.properties", kind: "file" }]),
      content: {
        path: "server.properties",
        content_base64: encodeUtf8Base64(original),
      },
    });
    mockApi.put.mockResolvedValue(undefined);
    renderPage();
    await openFiles();

    fireEvent.click(await screen.findByText(/server\.properties/));
    const editor = (await screen.findByLabelText(
      t("files.editorLabel"),
    )) as HTMLTextAreaElement;
    expect(editor.value).toBe(original);

    const edited = "motd=こんにちは 🎮\n";
    fireEvent.change(editor, { target: { value: edited } });
    fireEvent.click(screen.getByRole("button", { name: t("files.save") }));

    await waitFor(() => expect(mockApi.put).toHaveBeenCalled());
    const [putUrl, putInit] = mockApi.put.mock.calls[0];
    expect(putUrl).toBe(`${FILES_BASE}?path=server.properties`);
    const body = JSON.parse((putInit as { body: string }).body);
    expect(body.content_base64).toBe(encodeUtf8Base64(edited));
  });

  it("keeps a raw latin-1 byte in server.properties through an unrelated edit (#2851)", async () => {
    // 0xE9 is "é" in latin-1 and not valid UTF-8: an editor that read it as
    // UTF-8 would save EF BF BD in its place.
    routeGet({
      detail: server(),
      list: listing([{ name: "server.properties", kind: "file" }]),
      content: {
        path: "server.properties",
        content_base64: btoa("motd=Caf\xe9\nmax-players=20\n"),
      },
    });
    mockApi.put.mockResolvedValue(undefined);
    renderPage();
    await openFiles();

    fireEvent.click(await screen.findByText(/server\.properties/));
    const editor = (await screen.findByLabelText(
      t("files.editorLabel"),
    )) as HTMLTextAreaElement;
    expect(editor.value).toBe("motd=Café\nmax-players=20\n");

    fireEvent.change(editor, {
      target: { value: "motd=Café\nmax-players=30\n" },
    });
    fireEvent.click(screen.getByRole("button", { name: t("files.save") }));

    await waitFor(() => expect(mockApi.put).toHaveBeenCalled());
    const body = JSON.parse(
      (mockApi.put.mock.calls[0][1] as { body: string }).body,
    );
    expect(body.content_base64).toBe(btoa("motd=Caf\xe9\nmax-players=30\n"));
  });

  it("keeps a leading UTF-8 byte order mark through an unrelated edit", async () => {
    routeGet({
      detail: server(),
      list: listing([{ name: "config.yml", kind: "file" }]),
      content: {
        path: "config.yml",
        content_base64: btoa("\xef\xbb\xbfmotd: Caf\xc3\xa9\n"),
      },
    });
    mockApi.put.mockResolvedValue(undefined);
    renderPage();
    await openFiles();

    fireEvent.click(await screen.findByText(/config\.yml/));
    const editor = (await screen.findByLabelText(
      t("files.editorLabel"),
    )) as HTMLTextAreaElement;
    expect(editor.value).toBe("motd: Café\n");

    fireEvent.change(editor, { target: { value: "motd: Cafés\n" } });
    fireEvent.click(screen.getByRole("button", { name: t("files.save") }));

    await waitFor(() => expect(mockApi.put).toHaveBeenCalled());
    const body = JSON.parse(
      (mockApi.put.mock.calls[0][1] as { body: string }).body,
    );
    expect(body.content_base64).toBe(btoa("\xef\xbb\xbfmotd: Caf\xc3\xa9s\n"));
  });

  it("keeps CRLF line endings through an edit (#5404)", async () => {
    routeGet({
      detail: server(),
      list: listing([{ name: "config.yml", kind: "file" }]),
      content: {
        path: "config.yml",
        content_base64: btoa("a=1\r\nb=2\r\n"),
      },
    });
    mockApi.put.mockResolvedValue(undefined);
    renderPage();
    await openFiles();

    fireEvent.click(await screen.findByText(/config\.yml/));
    // A browser's textarea gives its value with LF only.
    fireEvent.change(await screen.findByLabelText(t("files.editorLabel")), {
      target: { value: "a=1\nb=2\nc=3\n" },
    });
    fireEvent.click(screen.getByRole("button", { name: t("files.save") }));

    await waitFor(() => expect(mockApi.put).toHaveBeenCalled());
    const body = JSON.parse(
      (mockApi.put.mock.calls[0][1] as { body: string }).body,
    );
    expect(atob(body.content_base64)).toBe("a=1\r\nb=2\r\nc=3\r\n");
  });

  it("refuses to save a character a latin-1 file cannot hold (#2851)", async () => {
    routeGet({
      detail: server(),
      list: listing([{ name: "server.properties", kind: "file" }]),
      content: {
        path: "server.properties",
        content_base64: btoa("motd=Caf\xe9\n"),
      },
    });
    mockApi.put.mockResolvedValue(undefined);
    renderPage();
    await openFiles();

    fireEvent.click(await screen.findByText(/server\.properties/));
    const editor = await screen.findByLabelText(t("files.editorLabel"));
    fireEvent.change(editor, { target: { value: "motd=Café 🐉\n" } });
    fireEvent.click(screen.getByRole("button", { name: t("files.save") }));

    expect(
      await screen.findByText(t("files.error.unencodableText")),
    ).toBeInTheDocument();
    expect(mockApi.put).not.toHaveBeenCalled();
  });

  // Before 1.20 Minecraft reads server.properties as latin-1 only, so the
  // editor reads and writes that one file as latin-1 whatever its bytes are.
  it("saves server.properties as latin-1 on a pre-1.20 server even when it was ASCII (#2851)", async () => {
    routeGet({
      detail: server({ mc_version: "1.19.4" }),
      list: listing([{ name: "server.properties", kind: "file" }]),
      content: {
        path: "server.properties",
        content_base64: btoa("motd=Cafe\n"),
      },
    });
    mockApi.put.mockResolvedValue(undefined);
    renderPage();
    await openFiles();

    fireEvent.click(await screen.findByText(/server\.properties/));
    const editor = await screen.findByLabelText(t("files.editorLabel"));
    fireEvent.change(editor, { target: { value: "motd=Café\n" } });
    fireEvent.click(screen.getByRole("button", { name: t("files.save") }));

    await waitFor(() => expect(mockApi.put).toHaveBeenCalled());
    const body = JSON.parse(
      (mockApi.put.mock.calls[0][1] as { body: string }).body,
    );
    // E9, not the UTF-8 C3 A9 the server would read back as "Ã©".
    expect(body.content_base64).toBe(btoa("motd=Caf\xe9\n"));
  });

  // Answer the first read of the open file with `before`, and hold the next
  // one, the refetch after a save, until the returned function answers it.
  function holdRefetch(detail: unknown, before: string, after: string) {
    const content = (bytes: string) => ({
      path: "server.properties",
      content_base64: btoa(bytes),
    });
    let release = () => {};
    const refetch = new Promise((resolve) => {
      release = () => resolve(content(after));
    });
    let reads = 0;
    mockApi.get.mockImplementation((path: string) => {
      if (path.includes("/files?path=") && !path.includes("list=")) {
        reads += 1;
        return reads === 1 ? Promise.resolve(content(before)) : refetch;
      }
      return Promise.resolve(
        path.includes("/files?path=")
          ? listing([{ name: "server.properties", kind: "file" }])
          : detail,
      );
    });
    return release;
  }

  it("shows the saved text, never the old one, from Save through the refetch (#4295)", async () => {
    // Every text the editor shows goes through this setter.
    const shown = vi.spyOn(HTMLTextAreaElement.prototype, "value", "set");
    // Latin-1 only, so a cache write in the wrong charset shows as mojibake.
    const releaseRefetch = holdRefetch(
      server({ mc_version: "1.19.4" }),
      "motd=Cafe\n",
      "motd=Caf\xe9\n",
    );
    mockApi.put.mockResolvedValue(undefined);
    const { queryClient } = renderPage();
    await openFiles();

    fireEvent.click(await screen.findByText(/server\.properties/));
    const editor = await screen.findByLabelText(t("files.editorLabel"));
    fireEvent.change(editor, { target: { value: "motd=Café\n" } });
    shown.mockClear();
    fireEvent.click(screen.getByRole("button", { name: t("files.save") }));

    expect(await screen.findByText(t("files.saved"))).toBeInTheDocument();
    // The draft is gone, so the editor shows the cached content.
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: t("files.save") }),
      ).toBeDisabled(),
    );
    const contentKey = ["files", "content", CID, SID, "server.properties"];
    expect(queryClient.isFetching({ queryKey: contentKey })).toBe(1);
    expect(editor).toHaveValue("motd=Café\n");

    releaseRefetch();
    await waitFor(() =>
      expect(queryClient.isFetching({ queryKey: contentKey })).toBe(0),
    );
    expect(editor).toHaveValue("motd=Café\n");
    expect(shown).not.toHaveBeenCalledWith("motd=Cafe\n");
  });

  it("keeps a draft typed while a save is in flight (#4295)", async () => {
    const releaseRefetch = holdRefetch(server(), "old\n", "saved\n");
    let finishSave = () => {};
    mockApi.put.mockReturnValue(
      new Promise<void>((resolve) => {
        finishSave = resolve;
      }),
    );
    const { queryClient } = renderPage();
    await openFiles();

    fireEvent.click(await screen.findByText(/server\.properties/));
    const editor = await screen.findByLabelText(t("files.editorLabel"));
    fireEvent.change(editor, { target: { value: "saved\n" } });
    fireEvent.click(screen.getByRole("button", { name: t("files.save") }));
    fireEvent.change(editor, { target: { value: "saved\nnewer\n" } });
    finishSave();

    expect(await screen.findByText(t("files.saved"))).toBeInTheDocument();
    expect(editor).toHaveValue("saved\nnewer\n");

    releaseRefetch();
    await waitFor(() =>
      expect(
        queryClient.isFetching({
          queryKey: ["files", "content", CID, SID, "server.properties"],
        }),
      ).toBe(0),
    );
    expect(editor).toHaveValue("saved\nnewer\n");
    expect(screen.getByRole("button", { name: t("files.save") })).toBeEnabled();
  });

  it("opens a binary file with no editor and shows metadata", async () => {
    const binary = btoa(String.fromCharCode(0x50, 0x4b, 0x03, 0x04, 0x00));
    routeGet({
      detail: server(),
      list: listing([{ name: "region.mca", kind: "file", size: 2048 }]),
      content: { path: "region.mca", content_base64: binary },
    });
    renderPage();
    await openFiles();

    fireEvent.click(await screen.findByText(/region\.mca/));
    expect(
      await screen.findByText(t("files.cannotPreview")),
    ).toBeInTheDocument();
    expect(screen.getByText(/2\.0 KB/)).toBeInTheDocument();
    expect(
      screen.queryByLabelText(t("files.editorLabel")),
    ).not.toBeInTheDocument();
  });

  it("shows the viewer when a file is selected, and closes on close button to the file's row (#6198)", async () => {
    routeGet({
      detail: server(),
      list: listing([
        { name: "a.txt", kind: "file" },
        { name: "readme.txt", kind: "file" },
      ]),
      content: {
        path: "readme.txt",
        content_base64: encodeUtf8Base64("hello"),
      },
    });
    renderPage();
    await openFiles();

    const row = await screen.findByRole("button", { name: "readme.txt" });
    act(() => row.focus());
    fireEvent.click(row);
    await screen.findByLabelText(t("files.editorLabel"));
    expect(document.querySelector(".file-layout.two-pane")).not.toBeNull();
    expect(document.querySelector(".file-viewer")).not.toBeNull();

    const close = screen.getByRole("button", { name: t("files.closeViewer") });
    act(() => close.focus());
    fireEvent.click(close);
    await waitFor(() =>
      expect(document.querySelector(".file-viewer")).toBeNull(),
    );
    expect(document.querySelector(".file-layout.two-pane")).toBeNull();
    // The close leaves with the viewer. The focus goes back to the row that
    // opened the file, which is not the listing's first.
    expect(row).toHaveFocus();
  });

  it("focuses the listing after the viewer's Delete (#6198)", async () => {
    let deleted = false;
    mockApi.get.mockImplementation((url: string) => {
      if (!url.includes("/files?path=")) return Promise.resolve(server());
      if (!url.includes("list=")) {
        return Promise.resolve({
          path: "a.txt",
          content_base64: encodeUtf8Base64("a"),
        });
      }
      return Promise.resolve(
        listing([
          ...(deleted ? [] : [{ name: "a.txt", kind: "file" as const }]),
          { name: "b.txt", kind: "file" },
        ]),
      );
    });
    mockApi.delete.mockImplementation(() => {
      deleted = true;
      return Promise.resolve(undefined);
    });
    renderPage();
    await openFiles();

    fireEvent.click(await screen.findByRole("button", { name: "a.txt" }));
    await screen.findByLabelText(t("files.editorLabel"));
    const del = within(fileViewer() as HTMLElement).getByRole("button", {
      name: t("files.delete"),
    });
    act(() => del.focus());
    fireEvent.click(del);
    fireEvent.click(
      screen.getByRole("button", { name: t("files.delete.confirm") }),
    );

    // The deleted file's row stays until the listing is read again, and the
    // focus then goes to the first row the listing has.
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: "a.txt" })).toBeNull(),
    );
    expect(fileViewer()).toBeNull();
    expect(screen.getByRole("button", { name: "b.txt" })).toHaveFocus();
  });

  it("follows the browser's Back and Forward, and asks first while a draft is held (#1484)", async () => {
    mockApi.get.mockImplementation((url: string) => {
      if (!url.includes("/files?path=")) return Promise.resolve(server());
      const params = new URL(url, "http://x").searchParams;
      const path = params.get("path") ?? "";
      if (!params.has("list")) {
        return Promise.resolve({
          path,
          content_base64: encodeUtf8Base64("current"),
        });
      }
      return Promise.resolve(
        listing(
          path === "plugins"
            ? [{ name: "a.yml", kind: "file" }]
            : [{ name: "plugins", kind: "directory" }],
        ),
      );
    });
    renderPageInBrowser();
    await openFiles();
    fireEvent.click(await screen.findByText(/plugins/));
    fireEvent.click(await screen.findByText(/a\.yml/));
    await screen.findByLabelText(t("files.editorLabel"));

    await browserGo(-1);
    expect(fileViewer()).toBeNull();
    expect(screen.getByText(/a\.yml/)).toBeInTheDocument();
    await browserGo(-1);
    expect(screen.queryByText(/a\.yml/)).not.toBeInTheDocument();
    await browserGo(1);
    expect(screen.getByText(/a\.yml/)).toBeInTheDocument();
    await browserGo(1);
    fireEvent.change(await screen.findByLabelText(t("files.editorLabel")), {
      target: { value: "DRAFT" },
    });

    // Back with a draft held puts the URL back and asks; Discard then goes.
    await browserGo(-1);
    expect(screen.getByText(t("files.unsaved.title"))).toBeInTheDocument();
    expect(urlParam("file")).toBe("plugins/a.yml");
    expect(screen.getByLabelText(t("files.editorLabel"))).toHaveValue("DRAFT");
    fireEvent.click(
      screen.getByRole("button", { name: t("files.unsaved.discard") }),
    );
    await waitFor(() => expect(fileViewer()).toBeNull());
    expect(urlParam("dir")).toBe("plugins");
    expect(urlParam("file")).toBeNull();
  });
});

describe("ServerFilesTab operations", () => {
  it("uploads via context menu with extract=false", async () => {
    routeGet({
      detail: server(),
      list: listing([{ name: "a.txt", kind: "file" }]),
    });
    mockPostFormWithProgress.mockResolvedValue(undefined);
    renderPage();
    await openFiles();
    await screen.findByText(/a\.txt/);

    const row = screen.getByText(/a\.txt/).closest("li") as HTMLElement;
    fireEvent.contextMenu(row, { clientX: 100, clientY: 200 });

    fireEvent.click(
      screen.getByRole("menuitem", { name: t("files.contextMenu.upload") }),
    );

    const file = new File(["x"], "world.zip");
    fireEvent.change(screen.getByLabelText(t("files.contextMenu.upload")), {
      target: { files: [file] },
    });

    await waitFor(() => expect(mockPostFormWithProgress).toHaveBeenCalled());
    const [url, form] = mockPostFormWithProgress.mock.calls[0];
    expect(url).toBe(`${FILES_BASE}/upload?path=&extract=false`);
    expect((form as FormData).get("file")).toBe(file);
  });

  // Once its body is sent the API writes or extracts the files even if the
  // client goes, so an abort would only hide them.
  it.each<[string, () => void]>([
    [
      "Upload",
      () => {
        fireEvent.click(
          screen.getByRole("menuitem", { name: t("files.contextMenu.upload") }),
        );
        fireEvent.change(screen.getByLabelText(t("files.contextMenu.upload")), {
          target: { files: [new File(["x"], "a.txt")] },
        });
      },
    ],
    [
      "Extract here",
      () =>
        fireEvent.click(
          screen.getByRole("menuitem", {
            name: t("files.contextMenu.extractHere"),
          }),
        ),
    ],
  ])(
    "offers Cancel while %s's body uploads, not once it is all sent (#5009)",
    async (_name, choose) => {
      resetUploadProgress();
      routeGet({
        detail: server(),
        list: listing([{ name: "world.zip", kind: "file" }]),
      });
      let onProgress: (loaded: number, total: number) => void = () => {};
      mockPostFormWithProgress.mockImplementation((_url, _form, progress) => {
        onProgress = progress;
        return new Promise(() => {});
      });
      renderPage();
      await openFiles();
      fireEvent.contextMenu(await screen.findByText(/world\.zip/));
      choose();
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
    },
  );

  it("creates a directory via context menu", async () => {
    routeGet({
      detail: server(),
      list: listing([{ name: "a.txt", kind: "file" }]),
    });
    mockApi.post.mockResolvedValue(undefined);
    renderPage();
    await openFiles();
    await screen.findByText(/a\.txt/);

    const row = screen.getByText(/a\.txt/).closest("li") as HTMLElement;
    fireEvent.contextMenu(row, { clientX: 100, clientY: 200 });

    fireEvent.click(
      screen.getByRole("menuitem", { name: t("files.contextMenu.newFolder") }),
    );
    fireEvent.change(screen.getByLabelText(t("files.folderName")), {
      target: { value: "datapacks" },
    });
    fireEvent.click(screen.getByRole("button", { name: t("files.create") }));

    await waitFor(() =>
      expect(mockApi.post).toHaveBeenCalledWith(
        `${FILES_BASE}/directories?path=datapacks`,
      ),
    );
  });

  // Upload and New folder live only in the Files menu. An empty folder has no
  // row to focus, so its message is a button that opens the empty-space menu:
  // Enter and Space click it, and Shift+F10 or the ContextMenu key fires
  // `contextmenu` at it.
  it("opens the Files menu from the message button of an empty folder (#4784)", async () => {
    routeGet({ detail: server(), list: listing([]) });
    renderPage();
    await openFiles();
    const trigger = await screen.findByRole("button", {
      name: `${t("files.empty")} ${t("files.emptyMenuHint")}`,
    });
    expect(trigger).toHaveAttribute("aria-haspopup", "menu");
    const expectFilesMenu = () => {
      expect(
        screen.getByRole("menuitem", { name: t("files.contextMenu.upload") }),
      ).toBeInTheDocument();
      expect(
        screen.getByRole("menuitem", {
          name: t("files.contextMenu.newFolder"),
        }),
      ).toBeInTheDocument();
    };

    trigger.focus();
    expect(trigger).toHaveFocus();
    fireEvent.contextMenu(trigger);
    expectFilesMenu();

    fireEvent.keyDown(document, { key: "Escape" });
    expect(screen.queryByRole("menu")).toBeNull();
    // Enter or Space on a native button: happy-dom does not turn the key into
    // the click a browser fires.
    fireEvent.click(trigger);
    expectFilesMenu();
  });

  // The gate reads the cached state, so a start can race past it. The 409 then
  // names the stop with the tab's neutral reason.
  it("names the stop neutrally when a folder create is refused server_unsettled (#4183)", async () => {
    routeGet({
      detail: server(),
      list: listing([{ name: "a.txt", kind: "file" }]),
    });
    mockApi.post.mockRejectedValue(
      new ApiError(409, { reason: "server_unsettled" }),
    );
    renderPage();
    await openFiles();
    await screen.findByText(/a\.txt/);

    const row = screen.getByText(/a\.txt/).closest("li") as HTMLElement;
    fireEvent.contextMenu(row, { clientX: 100, clientY: 200 });
    fireEvent.click(
      screen.getByRole("menuitem", { name: t("files.contextMenu.newFolder") }),
    );
    fireEvent.change(screen.getByLabelText(t("files.folderName")), {
      target: { value: "datapacks" },
    });
    fireEvent.click(screen.getByRole("button", { name: t("files.create") }));

    expect(
      await screen.findByText(t("files.error.notStopped")),
    ).toBeInTheDocument();
  });

  it("disables the Create button while the folder-create request is in flight", async () => {
    routeGet({
      detail: server(),
      list: listing([{ name: "a.txt", kind: "file" }]),
    });
    // Keep the create request pending so the busy state stays observable.
    let resolveCreate: (() => void) | undefined;
    mockApi.post.mockImplementation(
      () =>
        new Promise<void>((resolve) => {
          resolveCreate = resolve;
        }),
    );
    renderPage();
    await openFiles();
    await screen.findByText(/a\.txt/);

    const row = screen.getByText(/a\.txt/).closest("li") as HTMLElement;
    fireEvent.contextMenu(row, { clientX: 100, clientY: 200 });
    fireEvent.click(
      screen.getByRole("menuitem", { name: t("files.contextMenu.newFolder") }),
    );
    fireEvent.change(screen.getByLabelText(t("files.folderName")), {
      target: { value: "datapacks" },
    });

    const create = screen.getByRole("button", { name: t("files.create") });
    fireEvent.click(create);

    // While the POST is pending the button is disabled, so a double-click
    // cannot fire a second (conflicting) request.
    await waitFor(() => expect(create).toBeDisabled());
    fireEvent.click(create);
    expect(mockApi.post).toHaveBeenCalledTimes(1);

    resolveCreate?.();
  });

  it("renames an entry via context menu with a {from, to} body", async () => {
    routeGet({
      detail: server(),
      list: listing([{ name: "old.txt", kind: "file" }]),
    });
    mockApi.post.mockResolvedValue(undefined);
    renderPage();
    await openFiles();
    await screen.findByText(/old\.txt/);

    const row = screen.getByText(/old\.txt/).closest("li") as HTMLElement;
    fireEvent.contextMenu(row, { clientX: 100, clientY: 200 });

    fireEvent.click(
      screen.getByRole("menuitem", { name: t("files.contextMenu.rename") }),
    );
    const input = screen.getByLabelText(t("files.newName"));
    fireEvent.change(input, { target: { value: "new.txt" } });
    const confirm = screen
      .getAllByRole("button", { name: t("files.rename") })
      .at(-1) as HTMLButtonElement;
    fireEvent.click(confirm);

    await waitFor(() => expect(mockApi.post).toHaveBeenCalled());
    const [url, init] = mockApi.post.mock.calls[0];
    expect(url).toBe(`${FILES_BASE}/rename`);
    expect(JSON.parse((init as { body: string }).body)).toEqual({
      from: "old.txt",
      to: "new.txt",
    });
  });

  describe.each([
    ["Rename", "files.contextMenu.rename", "files.newName", "files.rename"],
    [
      "New folder",
      "files.contextMenu.newFolder",
      "files.folderName",
      "files.create",
    ],
  ] as const)(
    "%s to a taken name (#5727)",
    (_dialog, menuItem, label, confirm) => {
      // Sends the name "taken", and returns the refusal that answers it.
      async function sendTaken() {
        routeGet({
          detail: server(),
          list: listing([{ name: "old.txt", kind: "file" }]),
        });
        let refuse = () => {};
        mockApi.post.mockImplementation(
          () =>
            new Promise((_resolve, reject) => {
              refuse = () =>
                reject(new ApiError(409, { reason: "destination_exists" }));
            }),
        );
        renderPage();
        await openFiles();
        const row = (await screen.findByText(/old\.txt/)).closest("li");
        fireEvent.contextMenu(row as HTMLElement, { clientX: 1, clientY: 2 });
        fireEvent.click(screen.getByRole("menuitem", { name: t(menuItem) }));
        const dialog = within(screen.getByRole("dialog"));
        const input = dialog.getByLabelText(t(label));
        fireEvent.change(input, { target: { value: "taken" } });
        fireEvent.click(dialog.getByRole("button", { name: t(confirm) }));
        await waitFor(() => expect(mockApi.post).toHaveBeenCalled());
        return { dialog, input, refuse: () => act(async () => refuse()) };
      }

      it("keeps the dialog and says so until the name changes", async () => {
        const { dialog, input, refuse } = await sendTaken();
        await refuse();

        expect(
          await dialog.findByText(t("files.error.nameTaken")),
        ).toBeInTheDocument();
        expect(input).toHaveValue("taken");
        fireEvent.change(input, { target: { value: "free" } });
        expect(dialog.queryByText(t("files.error.nameTaken"))).toBeNull();
      });

      it("says nothing of a name typed since the request", async () => {
        const { dialog, input, refuse } = await sendTaken();
        fireEvent.change(input, { target: { value: "free" } });
        await refuse();

        await waitFor(() =>
          expect(
            dialog.getByRole("button", { name: t(confirm) }),
          ).toBeEnabled(),
        );
        expect(screen.queryByText(t("files.error.nameTaken"))).toBeNull();
      });

      it("says so in a toast once the dialog is closed", async () => {
        const { dialog, refuse } = await sendTaken();
        fireEvent.click(
          dialog.getByRole("button", { name: t("common.cancel") }),
        );
        await refuse();

        expect(
          await screen.findByText(t("files.error.nameTaken")),
        ).toBeInTheDocument();
      });
    },
  );

  it("deletes via context menu after confirm with ?path=", async () => {
    routeGet({
      detail: server(),
      list: listing([{ name: "junk.txt", kind: "file" }]),
    });
    mockApi.delete.mockResolvedValue(undefined);
    renderPage();
    await openFiles();
    await screen.findByText(/junk\.txt/);

    const row = screen.getByText(/junk\.txt/).closest("li") as HTMLElement;
    fireEvent.contextMenu(row, { clientX: 100, clientY: 200 });

    fireEvent.click(
      screen.getByRole("menuitem", { name: t("files.contextMenu.delete") }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("files.delete.confirm") }),
    );

    await waitFor(() =>
      expect(mockApi.delete).toHaveBeenCalledWith(
        `${FILES_BASE}?path=junk.txt`,
      ),
    );
  });

  // The delete confirm has no field, so its text asks for nothing to type.
  it.each([
    ["en", "This permanently deletes the selected file or directory."],
    ["ja", "選択したファイルまたはディレクトリを完全に削除します。"],
  ] as const)(
    "asks for nothing the delete confirm does not collect (%s)",
    async (language, body) => {
      routeGet({
        detail: server(),
        list: listing([{ name: "junk.txt", kind: "file" }]),
      });
      setLanguage(language);
      try {
        renderPage();
        await openFiles();
        const row = (await screen.findByText(/junk\.txt/)).closest(
          "li",
        ) as HTMLElement;
        fireEvent.contextMenu(row, { clientX: 100, clientY: 200 });
        fireEvent.click(
          screen.getByRole("menuitem", { name: t("files.contextMenu.delete") }),
        );

        expect(
          within(screen.getByRole("dialog")).getByText(body),
        ).toBeInTheDocument();
      } finally {
        act(() => {
          setLanguage("en");
        });
      }
    },
  );

  // A dialog opened in plugins/ acts on plugins/a.yml after a Back to the root,
  // which shows another a.yml and clears the selection. The menu, whose items
  // read the folder shown, closes on that change of folder.
  const openRowMenu = () =>
    fireEvent.contextMenu(
      screen
        .getByRole("checkbox", { name: "a.yml" })
        .closest("li") as HTMLElement,
      { clientX: 100, clientY: 200 },
    );
  const rowMenu = (item: keyof typeof en) => {
    openRowMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: t(item) }));
  };
  const selectA = () =>
    fireEvent.click(screen.getByRole("checkbox", { name: "a.yml" }));
  const type = (label: keyof typeof en, value: string) =>
    fireEvent.change(screen.getByLabelText(t(label)), { target: { value } });
  const click = (name: keyof typeof en) =>
    fireEvent.click(
      screen.getAllByRole("button", { name: t(name) }).at(-1) as HTMLElement,
    );
  const deletesA = () =>
    expect(mockApi.delete).toHaveBeenCalledWith(
      `${FILES_BASE}?path=plugins%2Fa.yml`,
    );
  const renames = (to: string) => () =>
    expect(mockApi.post).toHaveBeenCalledWith(`${FILES_BASE}/rename`, {
      body: JSON.stringify({ from: "plugins/a.yml", to }),
    });
  // The name of a dialog, what opens it, what confirms it, and what it sends.
  type DialogCase = [string, () => unknown, () => void, () => void];
  const menuDialogs: DialogCase[] = [
    [
      "the row delete",
      () => rowMenu("files.contextMenu.delete"),
      () => click("files.delete.confirm"),
      deletesA,
    ],
    [
      "the rename",
      () => {
        rowMenu("files.contextMenu.rename");
        type("files.newName", "b.yml");
      },
      () => click("files.rename"),
      renames("plugins/b.yml"),
    ],
    [
      "Move to…",
      () => rowMenu("files.contextMenu.moveTo"),
      () => {
        type("files.bulk.move.destLabel", "archive");
        click("files.bulk.move.confirm");
      },
      renames("archive/a.yml"),
    ],
    [
      "New folder",
      () => {
        rowMenu("files.contextMenu.newFolder");
        type("files.folderName", "datapacks");
      },
      () => click("files.create"),
      () =>
        expect(mockApi.post).toHaveBeenCalledWith(
          `${FILES_BASE}/directories?path=plugins%2Fdatapacks`,
        ),
    ],
  ];
  it.each<DialogCase>([
    ...menuDialogs,
    [
      "the row menu",
      openRowMenu,
      () => {},
      () => expect(screen.queryByRole("menu")).toBeNull(),
    ],
    [
      "the Delete key",
      () => {
        selectA();
        fireEvent.keyDown(document, { key: "Delete" });
      },
      () => click("files.delete.confirm"),
      deletesA,
    ],
    [
      "the bulk delete",
      () => {
        selectA();
        click("files.bulk.delete");
      },
      () => click("files.bulk.delete.confirm"),
      deletesA,
    ],
    [
      "F2",
      () => {
        selectA();
        fireEvent.keyDown(document, { key: "F2" });
        type("files.newName", "b.yml");
      },
      () => click("files.rename"),
      renames("plugins/b.yml"),
    ],
    [
      "the bulk move",
      () => {
        selectA();
        click("files.bulk.move");
      },
      () => {
        type("files.bulk.move.destLabel", "archive");
        click("files.bulk.move.confirm");
      },
      renames("archive/a.yml"),
    ],
    [
      "the upload over a.yml",
      () => {
        rowMenu("files.contextMenu.upload");
        fireEvent.change(screen.getByLabelText(t("files.contextMenu.upload")), {
          target: { files: [new File(["x"], "a.yml")] },
        });
        return screen.findByText(t("files.overwrite.title"));
      },
      () => click("files.overwrite.overwrite"),
      () =>
        expect(mockPostFormWithProgress.mock.calls[0]?.[0]).toBe(
          `${FILES_BASE}/upload?path=plugins&extract=false`,
        ),
    ],
  ])(
    "acts on what %s was opened for after a Back while its dialog is open",
    async (_name, open, confirm, sent) => {
      mockApi.get.mockImplementation((url: string) => {
        if (!url.includes("/files?path=")) return Promise.resolve(server());
        const path = new URL(url, "http://x").searchParams.get("path");
        return Promise.resolve(
          listing(
            path === "plugins"
              ? [{ name: "a.yml", kind: "file" }]
              : [
                  { name: "plugins", kind: "directory" },
                  { name: "a.yml", kind: "file" },
                ],
          ),
        );
      });
      mockApi.delete.mockResolvedValue(undefined);
      mockApi.post.mockResolvedValue(undefined);
      mockPostFormWithProgress.mockResolvedValue(undefined);
      renderPageInBrowser();
      await openFiles();
      fireEvent.click(await screen.findByText(/plugins/));
      await waitFor(() =>
        expect(screen.queryByRole("checkbox", { name: "plugins" })).toBeNull(),
      );
      await screen.findByRole("checkbox", { name: "a.yml" });
      await open();

      await browserGo(-1);
      await screen.findByRole("checkbox", { name: "plugins" });
      confirm();

      await waitFor(sent);
    },
  );

  // A folder with no cached listing unmounts the rows while it loads.
  it.each(menuDialogs)(
    "keeps the dialog of %s open over a Back to a folder that is still loading",
    async (_name, open, confirm, sent) => {
      mockApi.get.mockImplementation((url: string) => {
        if (!url.includes("/files?path=")) return Promise.resolve(server());
        const path = new URL(url, "http://x").searchParams.get("path");
        return path === "plugins"
          ? Promise.resolve(listing([{ name: "a.yml", kind: "file" }]))
          : new Promise(() => {});
      });
      mockApi.delete.mockResolvedValue(undefined);
      mockApi.post.mockResolvedValue(undefined);
      renderPageInBrowser("#files", "?dir=plugins#files");
      await screen.findByRole("checkbox", { name: "a.yml" });
      await open();

      await browserGo(-1);
      expect(screen.getByText(t("files.loading"))).toBeInTheDocument();
      confirm();

      await waitFor(sent);
    },
  );

  // Show a.yml and b.yml, and hold each delete, rename and new folder until
  // `land`.
  async function openTwoFilesWithHeldRequests() {
    const landings: (() => void)[] = [];
    const hold = () =>
      new Promise<void>((resolve) => {
        landings.push(resolve);
      });
    mockApi.get.mockImplementation((url: string) => {
      if (!url.includes("/files?path=")) return Promise.resolve(server());
      return Promise.resolve(
        url.includes("list=")
          ? listing([
              { name: "a.yml", kind: "file" },
              { name: "b.yml", kind: "file" },
            ])
          : { path: "b.yml", content_base64: encodeUtf8Base64("b: 1") },
      );
    });
    mockApi.delete.mockImplementation(hold);
    mockApi.post.mockImplementation(hold);
    renderPage();
    await openFiles();
    await screen.findByRole("checkbox", { name: "a.yml" });
    return {
      land: () => act(async () => landings.shift()?.()),
    };
  }

  it("keeps a rename dialog open when an earlier one's rename lands (#5436)", async () => {
    const { land } = await openTwoFilesWithHeldRequests();
    rowMenu("files.contextMenu.rename");
    type("files.newName", "c.yml");
    click("files.rename");
    await waitFor(() => expect(mockApi.post).toHaveBeenCalledTimes(1));
    fireEvent.keyDown(document, { key: "Escape" });
    expect(screen.queryByRole("dialog")).toBeNull();

    fireEvent.click(screen.getByRole("checkbox", { name: "b.yml" }));
    fireEvent.keyDown(document, { key: "F2" });
    type("files.newName", "d.yml");
    await land();
    await screen.findByText(t("files.renamed"));
    expect(screen.getByLabelText(t("files.newName"))).toHaveValue("d.yml");

    // Its own rename closes it.
    click("files.rename");
    await waitFor(() => expect(mockApi.post).toHaveBeenCalledTimes(2));
    await land();
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("keeps a delete dialog open and usable when an earlier one's delete lands (#5436)", async () => {
    const { land } = await openTwoFilesWithHeldRequests();
    fireEvent.click(screen.getByText(/b\.yml/));
    await screen.findByLabelText(t("files.editorLabel"));
    rowMenu("files.contextMenu.delete");
    click("files.delete.confirm");
    await waitFor(() => expect(mockApi.delete).toHaveBeenCalledTimes(1));
    fireEvent.keyDown(document, { key: "Escape" });
    expect(screen.queryByRole("dialog")).toBeNull();

    click("files.delete"); // the viewer's, of b.yml
    const confirm = screen.getByRole("button", {
      name: t("files.delete.confirm"),
    });
    expect(confirm).toBeEnabled();
    await land();
    await screen.findByText(t("files.deleted"));
    expect(confirm).toBeInTheDocument();

    // Its own delete closes it.
    fireEvent.click(confirm);
    await waitFor(() =>
      expect(mockApi.delete).toHaveBeenLastCalledWith(
        `${FILES_BASE}?path=b.yml`,
      ),
    );
    await land();
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("keeps a New folder dialog open when an earlier one's folder lands (#5436)", async () => {
    const { land } = await openTwoFilesWithHeldRequests();
    rowMenu("files.contextMenu.newFolder");
    type("files.folderName", "one");
    click("files.create");
    await waitFor(() => expect(mockApi.post).toHaveBeenCalledTimes(1));
    fireEvent.keyDown(document, { key: "Escape" });
    expect(screen.queryByRole("dialog")).toBeNull();

    rowMenu("files.contextMenu.newFolder");
    type("files.folderName", "two");
    await land();
    await screen.findByText(t("files.folderCreated"));
    expect(screen.getByLabelText(t("files.folderName"))).toHaveValue("two");

    // Its own request closes it.
    click("files.create");
    await waitFor(() => expect(mockApi.post).toHaveBeenCalledTimes(2));
    await land();
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  // Open a.txt, type a draft into it, then delete `name` from its context menu
  // with the API answering `answer`.
  async function deleteBesideADraft(name: string, answer: () => Promise<void>) {
    mockApi.get.mockImplementation((path: string) => {
      if (path.includes("/files?path=") && !path.includes("list=")) {
        return Promise.resolve({
          path: "a.txt",
          content_base64: encodeUtf8Base64("current"),
        });
      }
      if (path.includes("/files?path=")) {
        return Promise.resolve(
          listing([
            { name: "a.txt", kind: "file" },
            { name: "b.txt", kind: "file" },
          ]),
        );
      }
      return Promise.resolve(server());
    });
    mockApi.delete.mockImplementation(answer);
    renderPage();
    await openFiles();
    fireEvent.click(await screen.findByText(/a\.txt/));
    const editor = await screen.findByLabelText(t("files.editorLabel"));
    fireEvent.change(editor, { target: { value: "DRAFT" } });

    fireEvent.contextMenu(
      screen.getByRole("checkbox", { name }).closest("li") as HTMLElement,
      { clientX: 100, clientY: 200 },
    );
    fireEvent.click(
      screen.getByRole("menuitem", { name: t("files.contextMenu.delete") }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("files.delete.confirm") }),
    );
    await waitFor(() => expect(mockApi.delete).toHaveBeenCalled());
  }

  it("keeps the open file and its draft when the store stops answering a delete of another file (#3317)", async () => {
    await deleteBesideADraft("b.txt", () =>
      Promise.reject(new ApiError(503, { reason: "storage_unavailable" })),
    );

    expect(
      await screen.findByText(t("files.error.storageMayHaveApplied")),
    ).toBeInTheDocument();
    expect(screen.getByLabelText(t("files.editorLabel"))).toHaveValue("DRAFT");
    expect(
      screen.queryByText(t("files.unsaved.title")),
    ).not.toBeInTheDocument();
  });

  it("keeps the open file and its draft when another file is deleted (#4490)", async () => {
    await deleteBesideADraft("b.txt", () => Promise.resolve());

    expect(await screen.findByText(t("files.deleted"))).toBeInTheDocument();
    expect(screen.getByLabelText(t("files.editorLabel"))).toHaveValue("DRAFT");
    expect(
      screen.queryByText(t("files.unsaved.title")),
    ).not.toBeInTheDocument();
  });

  it("asks before it drops the draft of the open file it deleted (#4490)", async () => {
    await deleteBesideADraft("a.txt", () => Promise.resolve());

    expect(
      await screen.findByText(t("files.unsaved.title")),
    ).toBeInTheDocument();
    expect(screen.getByLabelText(t("files.editorLabel"))).toHaveValue("DRAFT");
  });

  // Open a.txt beside b.txt and the folder world2 (which holds x.txt), tick
  // its checkbox, and return its editor. Every delete and rename succeeds.
  async function openAndSelectA() {
    mockApi.get.mockImplementation((url: string) => {
      if (!url.includes("/files?path=")) return Promise.resolve(server());
      const path = new URL(url, "http://x").searchParams.get("path") ?? "";
      if (!url.includes("list=")) {
        return Promise.resolve({
          path,
          content_base64: encodeUtf8Base64(`text of ${path}`),
        });
      }
      if (path === "world2") {
        return Promise.resolve(listing([{ name: "x.txt", kind: "file" }]));
      }
      return Promise.resolve(
        listing([
          { name: "a.txt", kind: "file" },
          { name: "b.txt", kind: "file" },
          { name: "world2", kind: "directory" },
        ]),
      );
    });
    mockApi.delete.mockResolvedValue(undefined);
    mockApi.post.mockResolvedValue(undefined);
    renderPage();
    await openFiles();
    fireEvent.click(await screen.findByText(/a\.txt/));
    const editor = await screen.findByLabelText(t("files.editorLabel"));
    fireEvent.click(screen.getByRole("checkbox", { name: "a.txt" }));
    return editor;
  }

  // Type `archive` into the move dialog and confirm it.
  function moveToArchive() {
    fireEvent.change(screen.getByLabelText(t("files.bulk.move.destLabel")), {
      target: { value: "archive" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("files.bulk.move.confirm") }),
    );
  }

  async function expectViewerClosed() {
    await waitFor(() =>
      expect(
        screen.queryByLabelText(t("files.editorLabel")),
      ).not.toBeInTheDocument(),
    );
  }

  it("asks before it drops the draft of the open file it renamed with F2, then closes it (#4492)", async () => {
    const editor = await openAndSelectA();
    fireEvent.change(editor, { target: { value: "DRAFT" } });

    fireEvent.keyDown(document, { key: "F2" });
    fireEvent.change(screen.getByLabelText(t("files.newName")), {
      target: { value: "z.txt" },
    });
    fireEvent.click(
      screen
        .getAllByRole("button", { name: t("files.rename") })
        .at(-1) as HTMLElement,
    );

    expect(
      await screen.findByText(t("files.unsaved.title")),
    ).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", { name: t("files.unsaved.discard") }),
    );
    await expectViewerClosed();
  });

  it("closes the open file it moved with Move to… (#4492)", async () => {
    await openAndSelectA();

    fireEvent.contextMenu(
      screen
        .getByRole("checkbox", { name: "a.txt" })
        .closest("li") as HTMLElement,
      { clientX: 100, clientY: 200 },
    );
    fireEvent.click(
      screen.getByRole("menuitem", { name: t("files.contextMenu.moveTo") }),
    );
    moveToArchive();

    await expectViewerClosed();
  });

  it("closes the open file a bulk delete took (#4492)", async () => {
    await openAndSelectA();

    fireEvent.click(
      screen.getByRole("button", { name: t("files.bulk.delete") }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("files.bulk.delete.confirm") }),
    );

    await expectViewerClosed();
  });

  it("closes the open file a bulk move took (#4492)", async () => {
    await openAndSelectA();

    fireEvent.click(screen.getByRole("button", { name: t("files.bulk.move") }));
    moveToArchive();

    await expectViewerClosed();
  });

  it("moves nothing when a bulk move's folder is the items' own (#5484)", async () => {
    await openAndSelectA();

    fireEvent.click(screen.getByRole("button", { name: t("files.bulk.move") }));
    fireEvent.change(screen.getByLabelText(t("files.bulk.move.destLabel")), {
      target: { value: "/" },
    });
    await act(async () => {
      fireEvent.click(
        screen.getByRole("button", { name: t("files.bulk.move.confirm") }),
      );
      await new Promise((resolve) => setTimeout(resolve, 5));
    });

    expect(screen.queryByLabelText(t("files.bulk.move.destLabel"))).toBeNull();
    expect(mockApi.post).not.toHaveBeenCalled();
    expect(
      screen.queryByText(t("files.bulk.move.done", { done: 1 })),
    ).toBeNull();
    expect(screen.getByLabelText(t("files.editorLabel"))).toBeInTheDocument();
  });

  // Open a.txt and bulk-delete it, with the delete held until the returned
  // `release` runs, so the test can act in the tab while it is in flight.
  async function bulkDeleteTheOpenFileHeld() {
    let release = () => {};
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    await openAndSelectA();
    mockApi.delete.mockImplementation(() => held);
    fireEvent.click(
      screen.getByRole("button", { name: t("files.bulk.delete") }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("files.bulk.delete.confirm") }),
    );
    await waitFor(() => expect(mockApi.delete).toHaveBeenCalled());
    return async () => {
      await act(async () => release());
      await screen.findByText(t("files.bulk.delete.done", { done: 1 }));
    };
  }

  it("keeps another file and its draft opened while a delete of the open file was in flight (#4492)", async () => {
    const release = await bulkDeleteTheOpenFileHeld();

    fireEvent.click(screen.getByText(/b\.txt/));
    await waitFor(() =>
      expect(screen.getByLabelText(t("files.editorLabel"))).toHaveValue(
        "text of b.txt",
      ),
    );
    fireEvent.change(screen.getByLabelText(t("files.editorLabel")), {
      target: { value: "DRAFT-B" },
    });
    await release();

    expect(screen.getByLabelText(t("files.editorLabel"))).toHaveValue(
      "DRAFT-B",
    );
    expect(
      screen.queryByText(t("files.unsaved.title")),
    ).not.toBeInTheDocument();
  });

  it("stays in the folder entered while a delete of the open file was in flight (#4492)", async () => {
    const release = await bulkDeleteTheOpenFileHeld();

    fireEvent.click(screen.getByText(/world2/));
    await screen.findByText(/x\.txt/);
    await release();

    expect(screen.getByText(/x\.txt/)).toBeInTheDocument();
    expect(screen.queryByText(/b\.txt/)).not.toBeInTheDocument();
  });

  it("asks before it drops a draft typed while a delete of the open file was in flight (#4492)", async () => {
    const release = await bulkDeleteTheOpenFileHeld();

    fireEvent.change(screen.getByLabelText(t("files.editorLabel")), {
      target: { value: "DRAFT" },
    });
    await release();

    expect(
      await screen.findByText(t("files.unsaved.title")),
    ).toBeInTheDocument();
    expect(screen.getByLabelText(t("files.editorLabel"))).toHaveValue("DRAFT");
  });

  it("says a delete the store stopped answering may have landed, and lists again (#3317)", async () => {
    // The delete removed the file before the store stopped answering.
    let attempted = false;
    mockApi.get.mockImplementation((url: string) => {
      if (!url.includes("/files?path=")) return Promise.resolve(server());
      return Promise.resolve(
        listing(
          attempted
            ? [{ name: "keep.txt", kind: "file" }]
            : [
                { name: "junk.txt", kind: "file" },
                { name: "keep.txt", kind: "file" },
              ],
        ),
      );
    });
    mockApi.delete.mockImplementation(() => {
      attempted = true;
      return Promise.reject(
        new ApiError(503, { reason: "storage_unavailable" }),
      );
    });
    renderPage();
    await openFiles();

    fireEvent.contextMenu(
      (await screen.findByText(/junk\.txt/)).closest("li") as HTMLElement,
      { clientX: 100, clientY: 200 },
    );
    fireEvent.click(
      screen.getByRole("menuitem", { name: t("files.contextMenu.delete") }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("files.delete.confirm") }),
    );

    expect(
      await screen.findByText(t("files.error.storageMayHaveApplied")),
    ).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.queryByText(/junk\.txt/)).not.toBeInTheDocument(),
    );
    expect(screen.getByText(/keep\.txt/)).toBeInTheDocument();
  });

  // plugins/Foo/data/config.yml is the only file under plugins/Foo, beside
  // plugins/Bar.jar, and every delete lands. As on the object backend, a folder
  // made only by its files goes with the last of them, and so does a parent
  // that held only that folder: once config.yml is deleted, their listings
  // answer 404, and so does the file. Setting `pluginsGone` drops plugins too,
  // as a delete of Bar.jar after config.yml's would.
  function routeObjectBackendTree() {
    let deleted = false;
    const tree = { pluginsGone: false };
    mockApi.get.mockImplementation((url: string) => {
      if (!url.includes("/files?path=")) return Promise.resolve(server());
      const params = new URL(url, "http://x").searchParams;
      const dir = params.get("path");
      if (
        (deleted &&
          (dir === "plugins/Foo/data" ||
            dir === "plugins/Foo" ||
            dir === "plugins/Foo/data/config.yml")) ||
        (tree.pluginsGone && dir === "plugins")
      ) {
        return Promise.reject(new ApiError(404, { reason: "not_found" }));
      }
      if (!params.has("list")) {
        return Promise.resolve({
          path: dir,
          content_base64: encodeUtf8Base64("current"),
        });
      }
      const entries = {
        "": tree.pluginsGone
          ? []
          : [{ name: "plugins", kind: "directory" as const }],
        plugins: [
          { name: "Foo", kind: "directory" as const },
          { name: "Bar.jar", kind: "file" as const },
        ],
        "plugins/Foo": [{ name: "data", kind: "directory" as const }],
        "plugins/Foo/data": [{ name: "config.yml", kind: "file" as const }],
      }[dir ?? ""];
      return Promise.resolve(
        listing(
          deleted && dir === "plugins"
            ? [{ name: "Bar.jar", kind: "file" }]
            : (entries ?? []),
        ),
      );
    });
    mockApi.delete.mockImplementation(() => {
      deleted = true;
      return Promise.resolve(undefined);
    });
    return tree;
  }

  it("moves to the nearest folder still there when a delete empties the viewed one (#4271)", async () => {
    routeObjectBackendTree();
    renderPage();
    await openFiles();
    fireEvent.click(await screen.findByText(/plugins/));
    fireEvent.click(await screen.findByText(/Foo/));
    fireEvent.click(await screen.findByText(/data/));

    fireEvent.contextMenu(
      (await screen.findByText(/config\.yml/)).closest("li") as HTMLElement,
      { clientX: 100, clientY: 200 },
    );
    fireEvent.click(
      screen.getByRole("menuitem", { name: t("files.contextMenu.delete") }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("files.delete.confirm") }),
    );
    await waitFor(() =>
      expect(mockApi.delete).toHaveBeenCalledWith(
        `${FILES_BASE}?path=plugins%2FFoo%2Fdata%2Fconfig.yml`,
      ),
    );

    // Bar.jar shows in plugins' cached listing first; Foo leaves with the
    // refetch, from the listing and from the breadcrumbs.
    expect(await screen.findByText(/Bar\.jar/)).toBeInTheDocument();
    await waitFor(() => {
      expect(screen.queryByText(/Foo/)).not.toBeInTheDocument();
      expect(screen.queryByText(/config\.yml/)).not.toBeInTheDocument();
    });
  });

  it("closes the open file its delete took on Discard, though the delete emptied its folder (#4508)", async () => {
    routeObjectBackendTree();
    renderPageInBrowser();
    await openFiles();
    fireEvent.click(await screen.findByText(/plugins/));
    fireEvent.click(await screen.findByText(/Foo/));
    fireEvent.click(await screen.findByText(/data/));
    fireEvent.click(await screen.findByText(/config\.yml/));
    fireEvent.change(await screen.findByLabelText(t("files.editorLabel")), {
      target: { value: "DRAFT" },
    });

    fireEvent.contextMenu(
      screen
        .getByRole("checkbox", { name: "config.yml" })
        .closest("li") as HTMLElement,
      { clientX: 100, clientY: 200 },
    );
    fireEvent.click(
      screen.getByRole("menuitem", { name: t("files.contextMenu.delete") }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("files.delete.confirm") }),
    );
    // The draft asks first, while the tab steps up out of the gone folders.
    await screen.findByText(t("files.unsaved.title"));
    await waitFor(() => expect(urlParam("dir")).toBe("plugins"));
    await screen.findByText(/Bar\.jar/);

    const pushState = vi.spyOn(window.history, "pushState");
    const replaceState = vi.spyOn(window.history, "replaceState");
    const requested = mockApi.get.mock.calls.length;
    fireEvent.click(
      screen.getByRole("button", { name: t("files.unsaved.discard") }),
    );
    await waitFor(() => expect(fileViewer()).toBeNull());
    await waitFor(() => expect(window.location.search).toBe("?dir=plugins"));
    expect(await screen.findByText(/Bar\.jar/)).toBeInTheDocument();
    // Discard closes the file in the folder the tab shows: neither the URL nor
    // a request goes back into the gone folders.
    const intoGone = (url: unknown) => String(url).includes("plugins%2FFoo");
    expect(
      [...pushState.mock.calls, ...replaceState.mock.calls]
        .map((call) => call[2])
        .filter(intoGone),
    ).toEqual([]);
    expect(
      mockApi.get.mock.calls
        .slice(requested)
        .map(([url]) => url)
        .filter(intoGone),
    ).toEqual([]);
    expect(
      screen.queryByText(t("files.unsaved.title")),
    ).not.toBeInTheDocument();

    // The next Back lands on the entry the step-up left, and the tab follows.
    await browserGo(-1);
    expect(urlParam("file")).toBe("plugins/Foo/data/config.yml");
    expect(fileViewer()).not.toBeNull();
  });

  it("closes the open file on Discard after its Close in the folder the tab shows then, not the one it left (#4717)", async () => {
    const tree = routeObjectBackendTree();
    renderPageInBrowser();
    await openFiles();
    fireEvent.click(await screen.findByText(/plugins/));
    fireEvent.click(await screen.findByText(/Foo/));
    fireEvent.click(await screen.findByText(/data/));
    fireEvent.click(await screen.findByText(/config\.yml/));
    fireEvent.change(await screen.findByLabelText(t("files.editorLabel")), {
      target: { value: "DRAFT" },
    });

    // The delete steps the tab up to plugins behind the prompt; Cancel keeps
    // the draft open.
    fireEvent.contextMenu(
      screen
        .getByRole("checkbox", { name: "config.yml" })
        .closest("li") as HTMLElement,
      { clientX: 100, clientY: 200 },
    );
    fireEvent.click(
      screen.getByRole("menuitem", { name: t("files.contextMenu.delete") }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("files.delete.confirm") }),
    );
    await screen.findByText(t("files.unsaved.title"));
    await waitFor(() => expect(urlParam("dir")).toBe("plugins"));
    await screen.findByText(/Bar\.jar/);
    fireEvent.click(screen.getByRole("button", { name: t("common.cancel") }));
    await waitFor(() =>
      expect(
        screen.queryByText(t("files.unsaved.title")),
      ).not.toBeInTheDocument(),
    );

    // A bulk delete of Bar.jar, plugins' last file, is in flight while Close
    // asks first. It lands, and the tab steps up to the root.
    let release = () => {};
    const held = new Promise<void>((resolve) => {
      release = () => {
        tree.pluginsGone = true;
        resolve();
      };
    });
    mockApi.delete.mockImplementationOnce(() => held);
    fireEvent.click(screen.getByRole("checkbox", { name: "Bar.jar" }));
    fireEvent.click(
      screen.getByRole("button", { name: t("files.bulk.delete") }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("files.bulk.delete.confirm") }),
    );
    await waitFor(() => expect(mockApi.delete).toHaveBeenCalledTimes(2));
    fireEvent.click(
      screen.getByRole("button", { name: t("files.closeViewer") }),
    );
    await screen.findByText(t("files.unsaved.title"));
    await act(async () => release());
    await waitFor(() => expect(urlParam("dir")).toBeNull());
    await screen.findByText(t("files.empty"));

    const pushState = vi.spyOn(window.history, "pushState");
    const replaceState = vi.spyOn(window.history, "replaceState");
    const requested = mockApi.get.mock.calls.length;
    fireEvent.click(
      screen.getByRole("button", { name: t("files.unsaved.discard") }),
    );
    await waitFor(() => expect(fileViewer()).toBeNull());
    await waitFor(() => expect(window.location.search).toBe(""));
    // Neither the URL nor a listing goes back into plugins, which the tab
    // left while the prompt was open.
    const param = (url: unknown, name: string) =>
      new URL(String(url), "http://x").searchParams.get(name);
    const inPlugins = (path: string | null) =>
      path === "plugins" || Boolean(path?.startsWith("plugins/"));
    expect(
      [...pushState.mock.calls, ...replaceState.mock.calls]
        .map((call) => call[2])
        .filter((url) => inPlugins(param(url, "dir"))),
    ).toEqual([]);
    expect(
      mockApi.get.mock.calls
        .slice(requested)
        .map(([url]) => url)
        .filter(
          (url) => param(url, "list") !== null && inPlugins(param(url, "path")),
        ),
    ).toEqual([]);
    expect(screen.getByText(t("files.empty"))).toBeInTheDocument();
    expect(
      screen.queryByText(t("files.unsaved.title")),
    ).not.toBeInTheDocument();
  });

  it("shows a file deleted elsewhere as not found, not its old content, on Back to its entry (#4383)", async () => {
    let deleted = false;
    mockApi.get.mockImplementation((url: string) => {
      if (!url.includes("/files?path=")) return Promise.resolve(server());
      if (url.includes("list=")) {
        return Promise.resolve(
          listing(deleted ? [] : [{ name: "config.yml", kind: "file" }]),
        );
      }
      return deleted
        ? Promise.reject(new ApiError(404, { reason: "not_found" }))
        : Promise.resolve({
            path: "config.yml",
            content_base64: encodeUtf8Base64("old: 1"),
          });
    });
    renderPageInBrowser();
    await openFiles();
    fireEvent.click(await screen.findByText(/config\.yml/));
    expect(await screen.findByLabelText(t("files.editorLabel"))).toHaveValue(
      "old: 1",
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("files.closeViewer") }),
    );
    await waitFor(() => expect(fileViewer()).toBeNull());

    // Deleted outside this tab: only the refetch's 404 tells.
    deleted = true;
    await browserGo(-1);
    expect(urlParam("file")).toBe("config.yml");
    expect(
      await screen.findByText(t("files.error.notFound")),
    ).toBeInTheDocument();
    expect(
      screen.queryByLabelText(t("files.editorLabel")),
    ).not.toBeInTheDocument();
  });

  it("stays in the folder when a delete leaves a file in it (#4271)", async () => {
    let deleted = false;
    mockApi.get.mockImplementation((url: string) => {
      if (!url.includes("/files?path=")) return Promise.resolve(server());
      const dir = new URL(url, "http://x").searchParams.get("path");
      if (dir === "") {
        return Promise.resolve(
          listing([
            { name: "plugins", kind: "directory" },
            { name: "server.properties", kind: "file" },
          ]),
        );
      }
      return Promise.resolve(
        listing([
          ...(deleted ? [] : [{ name: "a.yml", kind: "file" as const }]),
          { name: "b.yml", kind: "file" },
        ]),
      );
    });
    mockApi.delete.mockImplementation(() => {
      deleted = true;
      return Promise.resolve(undefined);
    });
    renderPage();
    await openFiles();
    fireEvent.click(await screen.findByText(/plugins/));

    fireEvent.contextMenu(
      (await screen.findByText(/a\.yml/)).closest("li") as HTMLElement,
      { clientX: 100, clientY: 200 },
    );
    fireEvent.click(
      screen.getByRole("menuitem", { name: t("files.contextMenu.delete") }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("files.delete.confirm") }),
    );

    await waitFor(() =>
      expect(screen.queryByText(/a\.yml/)).not.toBeInTheDocument(),
    );
    expect(screen.getByText(/b\.yml/)).toBeInTheDocument();
    expect(screen.queryByText(/server\.properties/)).not.toBeInTheDocument();
  });

  it("downloads a file via context menu", async () => {
    routeGet({
      detail: server(),
      list: listing([{ name: "log.txt", kind: "file" }]),
    });
    renderPage();
    await openFiles();
    await screen.findByText(/log\.txt/);

    const row = screen.getByText(/log\.txt/).closest("li") as HTMLElement;
    fireEvent.contextMenu(row, { clientX: 100, clientY: 200 });

    fireEvent.click(
      screen.getByRole("menuitem", { name: t("files.contextMenu.download") }),
    );
    await waitFor(() =>
      expect(mockDownload.downloadFile).toHaveBeenCalledWith(
        `${FILES_BASE}/download?path=log.txt`,
        "log.txt",
        expect.any(AbortSignal),
      ),
    );
  });

  it("runs concurrent row downloads independently, aborting only on unmount (#1728)", async () => {
    routeGet({
      detail: server(),
      list: listing([
        { name: "a.txt", kind: "file" },
        { name: "b.txt", kind: "file" },
      ]),
    });
    // Emulate fetch's abort contract: stay pending until the signal fires.
    mockDownload.downloadFile.mockImplementation(
      (_path: string, _name: string, signal?: AbortSignal) =>
        new Promise<void>((_, reject) => {
          signal?.addEventListener("abort", () =>
            reject(new DOMException("aborted", "AbortError")),
          );
        }),
    );
    const { unmount } = renderPage();
    await openFiles();
    await screen.findByText(/a\.txt/);

    const startDownload = (name: RegExp) => {
      const row = screen.getByText(name).closest("li") as HTMLElement;
      fireEvent.contextMenu(row, { clientX: 100, clientY: 200 });
      fireEvent.click(
        screen.getByRole("menuitem", { name: t("files.contextMenu.download") }),
      );
    };

    startDownload(/a\.txt/);
    await waitFor(() =>
      expect(mockDownload.downloadFile).toHaveBeenCalledTimes(1),
    );
    startDownload(/b\.txt/);
    await waitFor(() =>
      expect(mockDownload.downloadFile).toHaveBeenCalledTimes(2),
    );

    // Concurrent row downloads are legitimate: neither cancels the other.
    const [first, second] = mockDownload.downloadFile.mock.calls.map(
      (c) => c[2] as AbortSignal,
    );
    expect(first.aborted).toBe(false);
    expect(second.aborted).toBe(false);

    unmount();

    // Leaving the view aborts everything still in flight.
    expect(first.aborted).toBe(true);
    expect(second.aborted).toBe(true);
  });

  it("viewer re-download supersedes the previous one without an error toast (#1728)", async () => {
    mockApi.get.mockImplementation((path: string) => {
      if (path.includes("/files?path=") && !path.includes("list=")) {
        return Promise.resolve({
          path: "notes.txt",
          content_base64: encodeUtf8Base64("hello\n"),
        });
      }
      if (path.includes("/files?path=")) {
        return Promise.resolve(listing([{ name: "notes.txt", kind: "file" }]));
      }
      return Promise.resolve(server());
    });
    // Emulate fetch's abort contract: stay pending until the signal fires.
    mockDownload.downloadFile.mockImplementation(
      (_path: string, _name: string, signal?: AbortSignal) =>
        new Promise<void>((_, reject) => {
          signal?.addEventListener("abort", () =>
            reject(new DOMException("aborted", "AbortError")),
          );
        }),
    );
    renderPage();
    await openFiles();
    fireEvent.click(await screen.findByText(/notes\.txt/));
    const downloadButton = await screen.findByRole("button", {
      name: t("files.download"),
    });

    fireEvent.click(downloadButton);
    await waitFor(() =>
      expect(mockDownload.downloadFile).toHaveBeenCalledTimes(1),
    );
    const firstSignal = mockDownload.downloadFile.mock
      .calls[0][2] as AbortSignal;

    fireEvent.click(downloadButton);
    await waitFor(() =>
      expect(mockDownload.downloadFile).toHaveBeenCalledTimes(2),
    );

    // Re-requesting the same file supersedes the stale attempt...
    expect(firstSignal.aborted).toBe(true);
    // ...and the intentional cancel must not surface as an error toast.
    expect(
      screen.queryByText(t("files.error.generic")),
    ).not.toBeInTheDocument();
  });

  it("aborts the file-content request when the tab unmounts mid-load (#1728)", async () => {
    mockApi.get.mockImplementation((path: string) => {
      if (path.includes("/files?path=") && !path.includes("list=")) {
        return new Promise(() => {}); // content GET stays in flight forever
      }
      if (path.includes("/files?path=")) {
        return Promise.resolve(listing([{ name: "notes.txt", kind: "file" }]));
      }
      return Promise.resolve(server());
    });
    const { unmount } = renderPage();
    await openFiles();

    fireEvent.click(await screen.findByText(/notes\.txt/));
    await waitFor(() =>
      expect(
        mockApi.get.mock.calls.some((c) =>
          (c[0] as string).includes("?path=notes.txt"),
        ),
      ).toBe(true),
    );
    const contentCall = mockApi.get.mock.calls.find((c) =>
      (c[0] as string).includes("?path=notes.txt"),
    ) as [string, { signal: AbortSignal }];
    expect(contentCall[1].signal.aborted).toBe(false);

    unmount();

    expect(contentCall[1].signal.aborted).toBe(true);
  });
});

describe("ServerFilesTab permission gating", () => {
  it("denies the tab entirely without file:read", async () => {
    mockCan = (code) => code !== "file:read";
    routeGet({ detail: server(), list: listing([]) });
    renderPage();
    await openFiles();

    expect(await screen.findByText(t("files.denied"))).toBeInTheDocument();
  });

  it("hides write controls without file:edit", async () => {
    mockCan = (code) => code !== "file:edit";
    routeGet({
      detail: server(),
      list: listing([{ name: "server.properties", kind: "file" }]),
    });
    renderPage();
    await openFiles();
    await screen.findByText(/server\.properties/);

    const row = screen
      .getByText(/server\.properties/)
      .closest("li") as HTMLElement;
    fireEvent.contextMenu(row, { clientX: 100, clientY: 200 });

    expect(
      screen.queryByRole("menuitem", { name: t("files.contextMenu.rename") }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("menuitem", { name: t("files.contextMenu.delete") }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("menuitem", { name: t("files.contextMenu.upload") }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("menuitem", {
        name: t("files.contextMenu.newFolder"),
      }),
    ).not.toBeInTheDocument();
  });

  it("routes a 403 through onForbidden (named-permission toast)", async () => {
    routeGet({
      detail: server(),
      list: listing([{ name: "x", kind: "file" }]),
    });
    mockApi.delete.mockRejectedValue(
      new ApiError(403, { reason: "forbidden", permission: "file:edit" }),
    );
    renderPage();
    await openFiles();
    await screen.findByText("x");

    const row = screen.getByText("x").closest("li") as HTMLElement;
    fireEvent.contextMenu(row, { clientX: 100, clientY: 200 });
    fireEvent.click(
      screen.getByRole("menuitem", { name: t("files.contextMenu.delete") }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("files.delete.confirm") }),
    );

    expect(
      await screen.findByText(
        t("permissions.deniedNamed", { permission: "file:edit" }),
      ),
    ).toBeInTheDocument();
  });
});

describe("ServerFilesTab search", () => {
  it("posts a {query, by, max_results} body and opens a hit in the viewer", async () => {
    mockApi.get.mockImplementation((path: string) => {
      // After clicking a hit, the browser re-lists the hit's parent directory.
      if (path.includes("path=world") && path.includes("list=")) {
        return Promise.resolve(listing([{ name: "level.dat", kind: "file" }]));
      }
      if (path.includes("/files/history")) {
        return Promise.resolve({ path: "world/level.dat", versions: [] });
      }
      if (path.includes("/files?path=") && !path.includes("list=")) {
        return Promise.resolve({
          path: "world/level.dat",
          content_base64: encodeUtf8Base64("seed=42\n"),
        });
      }
      if (path.includes("/files?path=")) {
        return Promise.resolve(listing([]));
      }
      return Promise.resolve(server());
    });
    mockApi.post.mockResolvedValue({
      paths: ["world/level.dat"],
      truncated: false,
    });
    renderPage();
    await openFiles();
    await screen.findByText(t("files.empty"));

    fireEvent.change(screen.getByLabelText(t("files.search.label")), {
      target: { value: "level" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("files.search.submit") }),
    );

    await waitFor(() => expect(mockApi.post).toHaveBeenCalled());
    const [searchUrl, searchInit] = mockApi.post.mock.calls[0];
    expect(searchUrl).toBe(`${FILES_BASE}/search`);
    expect(JSON.parse((searchInit as { body: string }).body)).toEqual({
      query: "level",
      by: "name",
      max_results: 100,
    });

    fireEvent.click(await screen.findByText("/world/level.dat"));
    await waitFor(() =>
      expect(mockApi.get).toHaveBeenCalledWith(
        `${FILES_BASE}?path=world%2Flevel.dat`,
        { signal: expect.any(AbortSignal) },
      ),
    );
  });

  it("says that a search without hits was cut short", async () => {
    routeGet({ detail: server(), list: listing([]) });
    mockApi.post.mockResolvedValue({ paths: [], truncated: true });
    renderPage();
    await openFiles();
    await screen.findByText(t("files.empty"));

    fireEvent.change(screen.getByLabelText(t("files.search.label")), {
      target: { value: "token" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("files.search.submit") }),
    );

    await screen.findByText(t("files.search.emptyTruncated"));
  });

  // A narrower query shows more only when the results were cut. The file limit can
  // end a search that already holds as many results as it asked for.
  it.each([
    ["results", 100, "files.search.truncated"],
    ["files", 100, "files.search.partial"],
    ["time", 1, "files.search.partial"],
  ] as const)(
    "words a search stopped by its %s limit with %s results as %s (#5824)",
    async (stoppedBy, found, key) => {
      routeGet({ detail: server(), list: listing([]) });
      mockApi.post.mockResolvedValue({
        paths: Array.from({ length: found }, (_, n) => `notes-${n}.txt`),
        truncated: true,
        stopped_by: stoppedBy,
      });
      renderPage();
      await openFiles();
      await screen.findByText(t("files.empty"));

      fireEvent.change(screen.getByLabelText(t("files.search.label")), {
        target: { value: "notes" },
      });
      fireEvent.click(
        screen.getByRole("button", { name: t("files.search.submit") }),
      );

      expect(await screen.findByText(t(key))).toBeInTheDocument();
      expect(
        document.querySelectorAll(".files-search .field-hint"),
      ).toHaveLength(1);
    },
  );

  it("searches by content and encodes a path with a space/ampersand hit", async () => {
    routeGet({ detail: server(), list: listing([]) });
    mockApi.post.mockResolvedValue({
      paths: ["config/a b & c.yml"],
      truncated: false,
    });
    renderPage();
    await openFiles();
    await screen.findByText(t("files.empty"));

    fireEvent.click(screen.getByLabelText(t("files.search.byContent")));
    fireEvent.change(screen.getByLabelText(t("files.search.label")), {
      target: { value: "token" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("files.search.submit") }),
    );

    await waitFor(() => expect(mockApi.post).toHaveBeenCalled());
    expect(JSON.parse(mockApi.post.mock.calls[0][1].body).by).toBe("content");

    // The encoded hit drives a content GET whose ?path= is fully URL-encoded.
    fireEvent.click(await screen.findByText("/config/a b & c.yml"));
    await waitFor(() =>
      expect(mockApi.get).toHaveBeenCalledWith(
        `${FILES_BASE}?path=${encodeURIComponent("config/a b & c.yml")}`,
        { signal: expect.any(AbortSignal) },
      ),
    );
  });

  // The listing leaves a `.dir` file out, so the hit has no row to delete it
  // from: the viewer it opens in deletes it.
  it("deletes a hit the listing leaves out from the viewer", async () => {
    mockApi.get.mockImplementation((path: string) => {
      if (path.includes("path=folder") && path.includes("list=")) {
        return Promise.resolve(
          listing([{ name: "random.bin", kind: "file", size: 16 }]),
        );
      }
      if (path.includes("/files?path=") && !path.includes("list=")) {
        return Promise.resolve({ path: "folder/.dir", content_base64: "" });
      }
      if (path.includes("/files?path=")) {
        return Promise.resolve(
          listing([{ name: "folder", kind: "directory" }]),
        );
      }
      return Promise.resolve(server());
    });
    mockApi.post.mockResolvedValue({
      paths: ["folder/.dir"],
      truncated: false,
    });
    mockApi.delete.mockResolvedValue(undefined);
    renderPage();
    await openFiles();
    await screen.findByText(/folder/);

    fireEvent.change(screen.getByLabelText(t("files.search.label")), {
      target: { value: ".dir" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("files.search.submit") }),
    );
    fireEvent.click(await screen.findByText("/folder/.dir"));
    await screen.findByRole("checkbox", { name: "random.bin" });
    const viewer = within(fileViewer() as HTMLElement);
    fireEvent.click(
      await viewer.findByRole("button", { name: t("files.delete") }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("files.delete.confirm") }),
    );

    await waitFor(() =>
      expect(mockApi.delete).toHaveBeenCalledWith(
        `${FILES_BASE}?path=folder%2F.dir`,
      ),
    );
    await waitFor(() => expect(fileViewer()).toBeNull());
    // The deleted file leaves the hits: none is left to open.
    expect(screen.queryByText("/folder/.dir")).toBeNull();
  });

  // A hit can outlive its file whatever took it: another user, the server,
  // or a search run before the change.
  it("names a hit whose file is gone in the pane it opens, which closes", async () => {
    mockApi.get.mockImplementation((path: string) => {
      if (path.includes("/files?path=") && !path.includes("list=")) {
        return Promise.reject(new ApiError(404, { reason: "not_found" }));
      }
      if (path.includes("/files?path=")) {
        return Promise.resolve(listing([]));
      }
      return Promise.resolve(server());
    });
    mockApi.post.mockResolvedValue({
      paths: ["plugins/gone.yml"],
      truncated: false,
    });
    renderPage();
    await openFiles();
    fireEvent.change(await screen.findByLabelText(t("files.search.label")), {
      target: { value: "gone" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("files.search.submit") }),
    );
    fireEvent.click(await screen.findByText("/plugins/gone.yml"));

    const viewer = within(fileViewer() as HTMLElement);
    expect(
      await viewer.findByText(t("files.error.notFound")),
    ).toBeInTheDocument();
    expect(viewer.getByText("/plugins/gone.yml")).toBeInTheDocument();
    fireEvent.click(
      viewer.getByRole("button", { name: t("files.closeViewer") }),
    );
    await waitFor(() => expect(fileViewer()).toBeNull());
  });

  // A search lists a.txt, b.txt and world/level.dat. Whatever takes a.txt, or
  // the folder world, takes its hits too; b.txt's stays.
  const rowMenuOf = (name: string, item: keyof typeof en) => {
    fireEvent.contextMenu(
      screen.getByRole("checkbox", { name }).closest("li") as HTMLElement,
      { clientX: 100, clientY: 200 },
    );
    fireEvent.click(screen.getByRole("menuitem", { name: t(item) }));
  };
  const click = (name: keyof typeof en) =>
    fireEvent.click(
      screen.getAllByRole("button", { name: t(name) }).at(-1) as HTMLElement,
    );
  it.each<[string, () => void, string]>([
    [
      "a row delete",
      () => {
        rowMenuOf("a.txt", "files.contextMenu.delete");
        click("files.delete.confirm");
      },
      "/a.txt",
    ],
    [
      "a folder's row delete",
      () => {
        rowMenuOf("world", "files.contextMenu.delete");
        click("files.delete.confirm");
      },
      "/world/level.dat",
    ],
    [
      "the Delete key",
      () => {
        fireEvent.click(screen.getByRole("checkbox", { name: "a.txt" }));
        fireEvent.keyDown(document, { key: "Delete" });
        click("files.delete.confirm");
      },
      "/a.txt",
    ],
    [
      "the bulk delete",
      () => {
        fireEvent.click(screen.getByRole("checkbox", { name: "a.txt" }));
        click("files.bulk.delete");
        click("files.bulk.delete.confirm");
      },
      "/a.txt",
    ],
    [
      "a rename",
      () => {
        rowMenuOf("a.txt", "files.contextMenu.rename");
        fireEvent.change(screen.getByLabelText(t("files.newName")), {
          target: { value: "z.txt" },
        });
        click("files.rename");
      },
      "/a.txt",
    ],
  ])("drops the hits %s takes", async (_name, take, gone) => {
    routeGet({
      detail: server(),
      list: listing([
        { name: "a.txt", kind: "file" },
        { name: "b.txt", kind: "file" },
        { name: "world", kind: "directory" },
      ]),
    });
    mockApi.post.mockResolvedValue({
      paths: ["a.txt", "b.txt", "world/level.dat"],
      truncated: false,
    });
    mockApi.delete.mockResolvedValue(undefined);
    renderPage();
    await openFiles();
    fireEvent.change(await screen.findByLabelText(t("files.search.label")), {
      target: { value: "t" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("files.search.submit") }),
    );
    await screen.findByText(gone);
    take();

    await waitFor(() => expect(screen.queryByText(gone)).toBeNull());
    expect(screen.getByText("/b.txt")).toBeInTheDocument();
  });
});

// Realistic version IDs: {ns_timestamp:020d}-{random_hex8}.
const VID1 = "01750852800000000000-a1b2c3d4"; // 2025-06-25T12:00:00Z
const VID2 = "01750939200000000000-b2c3d4e5"; // 2025-06-26T12:00:00Z

type FileVersion = components["schemas"]["FileVersionResponse"];

// A history entry, with no recorded origin unless one is given.
function version(
  versionId: string,
  origin: Partial<FileVersion> = {},
): FileVersion {
  return {
    version_id: versionId,
    size: 3,
    changed_by: null,
    changed_by_username: null,
    operation: null,
    ...origin,
  };
}

describe("versionDate helper", () => {
  it("converts a nanosecond-timestamp version ID to the correct Date", () => {
    const d = versionDate(VID1);
    expect(d.toISOString()).toBe("2025-06-25T12:00:00.000Z");
  });
});

describe("ServerFilesTab history + rollback", () => {
  it("shows formatted dates instead of raw version IDs", async () => {
    mockApi.get.mockImplementation((path: string) => {
      if (path.includes("/files/history")) {
        return Promise.resolve({
          path: "a b.txt",
          versions: [version(VID1), version(VID2)],
        });
      }
      if (path.includes("/files?path=") && !path.includes("list=")) {
        return Promise.resolve({
          path: "a b.txt",
          content_base64: encodeUtf8Base64("hi\n"),
        });
      }
      if (path.includes("/files?path=")) {
        return Promise.resolve(listing([{ name: "a b.txt", kind: "file" }]));
      }
      return Promise.resolve(server());
    });
    renderPage();
    await openFiles();

    fireEvent.click(await screen.findByText(/a b\.txt/));
    await screen.findByLabelText(t("files.editorLabel"));
    fireEvent.click(screen.getByRole("button", { name: t("files.history") }));

    // The dates show, not the raw version IDs.
    const date1 = versionDate(VID1).toLocaleString();
    const date2 = versionDate(VID2).toLocaleString();
    expect(await screen.findByText(date1)).toBeInTheDocument();
    expect(screen.getByText(date2)).toBeInTheDocument();

    expect(screen.queryByText(VID1)).not.toBeInTheDocument();
    expect(screen.queryByText(VID2)).not.toBeInTheDocument();

    expect(screen.getByText(t("files.history.hintRows"))).toBeInTheDocument();
    await waitFor(() =>
      expect(mockApi.get).toHaveBeenCalledWith(
        `${FILES_BASE}/history?path=a%20b.txt`,
        { signal: expect.any(AbortSignal) },
      ),
    );
  });

  it("shows who made each change and how, and Not recorded without an origin", async () => {
    // Each row names the user who changed the file away from that version, and
    // the operation by its audit label.
    mockApi.get.mockImplementation((path: string) => {
      if (path.includes("/files/history")) {
        return Promise.resolve({
          path: "a.txt",
          versions: [
            version(VID2, {
              changed_by: "0b6f3c1e-1111-4222-8333-944455556666",
              changed_by_username: "alice",
              operation: "file:write",
            }),
            version(VID1),
          ],
        });
      }
      if (path.includes("/files?path=") && !path.includes("list=")) {
        return Promise.resolve({
          path: "a.txt",
          content_base64: encodeUtf8Base64("hi\n"),
        });
      }
      if (path.includes("/files?path=")) {
        return Promise.resolve(listing([{ name: "a.txt", kind: "file" }]));
      }
      return Promise.resolve(server());
    });
    renderPage();
    await openFiles();

    fireEvent.click(await screen.findByText(/a\.txt/));
    await screen.findByLabelText(t("files.editorLabel"));
    fireEvent.click(screen.getByRole("button", { name: t("files.history") }));

    const drawer = await screen.findByRole("dialog", {
      name: t("files.history.title"),
    });
    // The rows, not the hint's list items: each row offers Show changes.
    const [changed, unrecorded] = (
      await within(drawer).findAllByRole("button", {
        name: t("files.history.showChanges"),
      })
    ).map((button) => button.closest("li") as HTMLElement);
    expect(within(changed).getByText("alice")).toBeInTheDocument();
    expect(
      within(changed).getByText(t("communitySettings.audit.op.file:write")),
    ).toBeInTheDocument();
    expect(
      within(unrecorded).getByText(t("files.history.notRecorded")),
    ).toBeInTheDocument();
  });

  it("rolls back to a version after confirm with {version_id} body and an encoded path", async () => {
    mockApi.get.mockImplementation((path: string) => {
      if (path.includes("/files/history")) {
        return Promise.resolve({ path: "a b.txt", versions: [version(VID1)] });
      }
      if (path.includes("/files?path=") && !path.includes("list=")) {
        return Promise.resolve({
          path: "a b.txt",
          content_base64: encodeUtf8Base64("hi\n"),
        });
      }
      if (path.includes("/files?path=")) {
        return Promise.resolve(listing([{ name: "a b.txt", kind: "file" }]));
      }
      return Promise.resolve(server());
    });
    mockApi.post.mockResolvedValue(undefined);
    renderPage();
    await openFiles();

    fireEvent.click(await screen.findByText(/a b\.txt/));
    await screen.findByLabelText(t("files.editorLabel"));
    fireEvent.click(screen.getByRole("button", { name: t("files.history") }));
    const date1 = versionDate(VID1).toLocaleString();
    await screen.findByText(date1);

    fireEvent.click(
      screen.getByRole("button", { name: t("files.history.rollback") }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("files.rollback.confirm") }),
    );

    await waitFor(() => expect(mockApi.post).toHaveBeenCalled());
    const [url, init] = mockApi.post.mock.calls[0];
    expect(url).toBe(`${FILES_BASE}/rollback?path=a%20b.txt`);
    // The raw version ID is sent to the API, not the formatted date.
    expect(JSON.parse((init as { body: string }).body)).toEqual({
      version_id: VID1,
    });
  });

  it("previews a version's content read-only when its date is clicked", async () => {
    mockApi.get.mockImplementation((path: string) => {
      if (path.includes("/files/version")) {
        return Promise.resolve({
          path: "a b.txt",
          content_base64: encodeUtf8Base64("OLD VERSION"),
        });
      }
      if (path.includes("/files/history")) {
        return Promise.resolve({ path: "a b.txt", versions: [version(VID1)] });
      }
      if (path.includes("/files?path=") && !path.includes("list=")) {
        return Promise.resolve({
          path: "a b.txt",
          content_base64: encodeUtf8Base64("current"),
        });
      }
      if (path.includes("/files?path=")) {
        return Promise.resolve(listing([{ name: "a b.txt", kind: "file" }]));
      }
      return Promise.resolve(server());
    });
    renderPage();
    await openFiles();

    fireEvent.click(await screen.findByText(/a b\.txt/));
    await screen.findByLabelText(t("files.editorLabel"));
    fireEvent.click(screen.getByRole("button", { name: t("files.history") }));

    const date1 = versionDate(VID1).toLocaleString();
    fireEvent.click(await screen.findByText(date1));

    expect(
      await screen.findByText(t("files.history.preview.title")),
    ).toBeInTheDocument();
    // The version's bytes render read-only (not the current file's content).
    const previewArea = await screen.findByDisplayValue("OLD VERSION");
    expect(previewArea).toHaveAttribute("readonly");

    await waitFor(() =>
      expect(mockApi.get).toHaveBeenCalledWith(
        `${FILES_BASE}/version?path=a%20b.txt&version_id=${VID1}`,
        { signal: expect.any(AbortSignal) },
      ),
    );
  });

  it("shows a previewed version's text after its rollback while the refetch is held (#4097)", async () => {
    let reads = 0;
    mockApi.get.mockImplementation((path: string) => {
      if (path.includes("/files/version")) {
        return Promise.resolve({
          path: "a b.txt",
          content_base64: encodeUtf8Base64("restored"),
        });
      }
      if (path.includes("/files/history")) {
        return Promise.resolve({ path: "a b.txt", versions: [version(VID1)] });
      }
      if (path.includes("/files?path=") && !path.includes("list=")) {
        reads += 1;
        return reads === 1
          ? Promise.resolve({
              path: "a b.txt",
              content_base64: encodeUtf8Base64("current"),
            })
          : new Promise(() => {});
      }
      if (path.includes("/files?path=")) {
        return Promise.resolve(listing([{ name: "a b.txt", kind: "file" }]));
      }
      return Promise.resolve(server());
    });
    mockApi.post.mockResolvedValue(undefined);
    renderPage();
    await openFiles();

    fireEvent.click(await screen.findByText(/a b\.txt/));
    const editor = await screen.findByLabelText(t("files.editorLabel"));
    fireEvent.change(editor, { target: { value: "draft" } });
    fireEvent.click(screen.getByRole("button", { name: t("files.history") }));
    fireEvent.click(
      await screen.findByText(versionDate(VID1).toLocaleString()),
    );
    await screen.findByDisplayValue("restored");
    fireEvent.click(
      screen.getByRole("button", { name: t("files.history.preview.close") }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("files.history.rollback") }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("files.rollback.confirm") }),
    );

    expect(await screen.findByText(t("files.rolledBack"))).toBeInTheDocument();
    expect(reads).toBe(2);
    expect(editor).toHaveValue("restored");
  });

  it("reads the open file again after a rollback the store stopped answering during (#3317)", async () => {
    let reads = 0;
    let landed = false;
    mockApi.get.mockImplementation((path: string) => {
      if (path.includes("/files/history")) {
        return Promise.resolve({ path: "a b.txt", versions: [version(VID1)] });
      }
      if (path.includes("/files?path=") && !path.includes("list=")) {
        reads += 1;
        return Promise.resolve({
          path: "a b.txt",
          content_base64: encodeUtf8Base64(landed ? "restored" : "current"),
        });
      }
      if (path.includes("/files?path=")) {
        return Promise.resolve(listing([{ name: "a b.txt", kind: "file" }]));
      }
      return Promise.resolve(server());
    });
    // The rollback landed before the store stopped answering.
    mockApi.post.mockImplementation(() => {
      landed = true;
      return Promise.reject(
        new ApiError(503, { reason: "storage_unavailable" }),
      );
    });
    renderPage();
    await openFiles();

    fireEvent.click(await screen.findByText(/a b\.txt/));
    const editor = await screen.findByLabelText(t("files.editorLabel"));
    expect(editor).toHaveValue("current");
    fireEvent.click(screen.getByRole("button", { name: t("files.history") }));
    fireEvent.click(
      await screen.findByRole("button", { name: t("files.history.rollback") }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("files.rollback.confirm") }),
    );

    expect(
      await screen.findByText(t("files.error.storageMayHaveApplied")),
    ).toBeInTheDocument();
    await waitFor(() => expect(editor).toHaveValue("restored"));
    expect(reads).toBe(2);
  });

  // A rollback to a version over 4 MiB leaves a file the read refuses: the text
  // from before it is neither shown nor offered to a Save over it.
  it("offers no save of the old text after a rollback to a version over 4 MiB (#5044)", async () => {
    let reads = 0;
    mockApi.get.mockImplementation((path: string) => {
      if (path.includes("/files/history")) {
        return Promise.resolve({
          path: "a.txt",
          versions: [version(VID1, { size: MAX_EDIT_BYTES + 1 })],
        });
      }
      if (path.includes("/files?path=") && !path.includes("list=")) {
        reads += 1;
        return reads === 1
          ? Promise.resolve({
              path: "a.txt",
              content_base64: encodeUtf8Base64("small current\n"),
            })
          : Promise.reject(new ApiError(413, { reason: "file_too_large" }));
      }
      if (path.includes("/files?path=")) {
        return Promise.resolve(
          listing([{ name: "a.txt", kind: "file", size: 14 }]),
        );
      }
      return Promise.resolve(server());
    });
    mockApi.post.mockResolvedValue(undefined);
    renderPage(undefined, createQueryClient());
    await openFiles();

    fireEvent.click(await screen.findByText(/a\.txt/));
    await screen.findByLabelText(t("files.editorLabel"));
    fireEvent.click(screen.getByRole("button", { name: t("files.history") }));
    fireEvent.click(
      await screen.findByRole("button", { name: t("files.history.rollback") }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("files.rollback.confirm") }),
    );
    await screen.findByText(t("files.rolledBack"));
    fireEvent.keyDown(document, { key: "Escape" });

    expect(
      await screen.findByText(t("files.error.readTooLarge")),
    ).toBeInTheDocument();
    expect(
      screen.queryByLabelText(t("files.editorLabel")),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: t("files.save") }),
    ).not.toBeInTheDocument();
  });

  // A version over 4 MiB has no preview to show after its rollback, so the text
  // from before it leaves the view until the read lands, and the read's 413
  // leaves nothing to save.
  it("offers no old text to type into while a rollback's read is in flight (#5044)", async () => {
    let reads = 0;
    let refuse: (error: unknown) => void = () => {};
    mockApi.get.mockImplementation((path: string) => {
      if (path.includes("/files/history")) {
        return Promise.resolve({
          path: "a.txt",
          versions: [version(VID1, { size: MAX_EDIT_BYTES + 1 })],
        });
      }
      if (path.includes("/files?path=") && !path.includes("list=")) {
        reads += 1;
        return reads === 1
          ? Promise.resolve({
              path: "a.txt",
              content_base64: encodeUtf8Base64("small current\n"),
            })
          : new Promise((_resolve, reject) => {
              refuse = reject;
            });
      }
      if (path.includes("/files?path=")) {
        return Promise.resolve(
          listing([{ name: "a.txt", kind: "file", size: 14 }]),
        );
      }
      return Promise.resolve(server());
    });
    mockApi.post.mockResolvedValue(undefined);
    renderPage(undefined, createQueryClient());
    await openFiles();

    fireEvent.click(await screen.findByText(/a\.txt/));
    const editor = await screen.findByLabelText(t("files.editorLabel"));
    fireEvent.click(screen.getByRole("button", { name: t("files.history") }));
    fireEvent.click(
      await screen.findByRole("button", { name: t("files.history.rollback") }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("files.rollback.confirm") }),
    );
    await screen.findByText(t("files.rolledBack"));
    await waitFor(() => expect(reads).toBe(2));
    fireEvent.keyDown(document, { key: "Escape" });
    expect(editor).not.toBeInTheDocument();
    await act(async () => {
      refuse(new ApiError(413, { reason: "file_too_large" }));
    });

    expect(
      await screen.findByText(t("files.error.readTooLarge")),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: t("files.save") }),
    ).not.toBeInTheDocument();
    expect(mockApi.put).not.toHaveBeenCalled();
  });

  // A rollback to a version not previewed drops the text from before it: a read
  // after it that fails shows its error, not that text.
  it("offers no save of the old text when a rollback's read fails (#5117)", async () => {
    let reads = 0;
    mockApi.get.mockImplementation((path: string) => {
      if (path.includes("/files/history")) {
        return Promise.resolve({ path: "a.txt", versions: [version(VID1)] });
      }
      if (path.includes("/files?path=") && !path.includes("list=")) {
        reads += 1;
        return reads === 1
          ? Promise.resolve({
              path: "a.txt",
              content_base64: encodeUtf8Base64("current\n"),
            })
          : Promise.reject(new ApiError(500, { reason: "internal" }));
      }
      if (path.includes("/files?path=")) {
        return Promise.resolve(listing([{ name: "a.txt", kind: "file" }]));
      }
      return Promise.resolve(server());
    });
    mockApi.post.mockResolvedValue(undefined);
    renderPage();
    await openFiles();

    fireEvent.click(await screen.findByText(/a\.txt/));
    await screen.findByLabelText(t("files.editorLabel"));
    fireEvent.click(screen.getByRole("button", { name: t("files.history") }));
    fireEvent.click(
      await screen.findByRole("button", { name: t("files.history.rollback") }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("files.rollback.confirm") }),
    );
    await screen.findByText(t("files.rolledBack"));
    await waitFor(() => expect(reads).toBe(2));
    fireEvent.keyDown(document, { key: "Escape" });

    expect(await screen.findByText(t("files.openError"))).toBeInTheDocument();
    expect(
      screen.queryByLabelText(t("files.editorLabel")),
    ).not.toBeInTheDocument();
  });

  // The text from before a rollback is not in the cache a reopened viewer reads
  // from: it waits for the file's read instead.
  it("offers no save of the old text in a viewer reopened during a rollback's read (#5117)", async () => {
    let reads = 0;
    let answer: (content: unknown) => void = () => {};
    mockApi.get.mockImplementation((path: string) => {
      if (path.includes("/files/history")) {
        return Promise.resolve({ path: "a.txt", versions: [version(VID1)] });
      }
      if (path.includes("/files?path=") && !path.includes("list=")) {
        reads += 1;
        return reads === 1
          ? Promise.resolve({
              path: "a.txt",
              content_base64: encodeUtf8Base64("current\n"),
            })
          : new Promise((resolve) => {
              answer = resolve;
            });
      }
      if (path.includes("/files?path=")) {
        return Promise.resolve(listing([{ name: "a.txt", kind: "file" }]));
      }
      return Promise.resolve(server());
    });
    mockApi.post.mockResolvedValue(undefined);
    renderPage();
    await openFiles();

    fireEvent.click(await screen.findByText(/a\.txt/));
    await screen.findByLabelText(t("files.editorLabel"));
    fireEvent.click(screen.getByRole("button", { name: t("files.history") }));
    fireEvent.click(
      await screen.findByRole("button", { name: t("files.history.rollback") }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("files.rollback.confirm") }),
    );
    await screen.findByText(t("files.rolledBack"));
    await waitFor(() => expect(reads).toBe(2));
    fireEvent.keyDown(document, { key: "Escape" });
    fireEvent.click(
      screen.getByRole("button", { name: t("files.closeViewer") }),
    );
    fireEvent.click(await screen.findByText(/a\.txt/));

    expect(await screen.findByText(t("files.loading"))).toBeInTheDocument();
    expect(
      screen.queryByLabelText(t("files.editorLabel")),
    ).not.toBeInTheDocument();
    await act(async () => {
      answer({ path: "a.txt", content_base64: encodeUtf8Base64("restored\n") });
    });
    expect(await screen.findByLabelText(t("files.editorLabel"))).toHaveValue(
      "restored\n",
    );
  });

  // A viewer reopened while the rollback of a version the drawer read is in
  // flight takes no typing until it answers, so no draft of the text from
  // before the rollback outlives it.
  it("offers no save of the old text typed into a viewer reopened while the rollback of a previewed version is in flight (#5117)", async () => {
    let reads = 0;
    let landed: (value: unknown) => void = () => {};
    mockApi.get.mockImplementation((path: string) => {
      if (path.includes("/files/version")) {
        return Promise.resolve({
          path: "a.txt",
          content_base64: encodeUtf8Base64("restored\n"),
        });
      }
      if (path.includes("/files/history")) {
        return Promise.resolve({ path: "a.txt", versions: [version(VID1)] });
      }
      if (path.includes("/files?path=") && !path.includes("list=")) {
        reads += 1;
        return Promise.resolve({
          path: "a.txt",
          content_base64: encodeUtf8Base64(
            reads <= 2 ? "current\n" : "restored\n",
          ),
        });
      }
      if (path.includes("/files?path=")) {
        return Promise.resolve(listing([{ name: "a.txt", kind: "file" }]));
      }
      return Promise.resolve(server());
    });
    mockApi.post.mockImplementation(
      () =>
        new Promise((resolve) => {
          landed = resolve;
        }),
    );
    renderPage();
    await openFiles();

    fireEvent.click(await screen.findByText(/a\.txt/));
    await screen.findByLabelText(t("files.editorLabel"));
    fireEvent.click(screen.getByRole("button", { name: t("files.history") }));
    fireEvent.click(
      await screen.findByText(versionDate(VID1).toLocaleString()),
    );
    await screen.findByDisplayValue(/restored/);
    fireEvent.click(
      screen.getByRole("button", { name: t("files.history.preview.close") }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("files.history.rollback") }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("files.rollback.confirm") }),
    );
    await waitFor(() => expect(mockApi.post).toHaveBeenCalled());
    fireEvent.keyDown(document, { key: "Escape" });
    fireEvent.keyDown(document, { key: "Escape" });
    fireEvent.click(
      screen.getByRole("button", { name: t("files.closeViewer") }),
    );
    fireEvent.click(await screen.findByText(/a\.txt/));
    const editor = await screen.findByLabelText(t("files.editorLabel"));
    await waitFor(() => expect(reads).toBe(2));
    fireEvent.change(editor, { target: { value: "current\ntyped\n" } });
    await act(async () => {
      landed(undefined);
    });

    await screen.findByText(t("files.rolledBack"));
    await waitFor(() => expect(editor).toHaveValue("restored\n"));
    expect(
      screen.getByRole("button", { name: t("files.save") }),
    ).toBeDisabled();
  });

  // A save in flight holds the rollback's confirm: one that answered after the
  // rollback would put the text from before it back in the editor.
  it("holds a rollback while a save of the file is in flight (#5117)", async () => {
    let saved: (value: unknown) => void = () => {};
    mockApi.get.mockImplementation((path: string) => {
      if (path.includes("/files/history")) {
        return Promise.resolve({ path: "a.txt", versions: [version(VID1)] });
      }
      if (path.includes("/files?path=") && !path.includes("list=")) {
        return Promise.resolve({
          path: "a.txt",
          content_base64: encodeUtf8Base64("current\n"),
        });
      }
      if (path.includes("/files?path=")) {
        return Promise.resolve(listing([{ name: "a.txt", kind: "file" }]));
      }
      return Promise.resolve(server());
    });
    mockApi.put.mockImplementation(
      () =>
        new Promise((resolve) => {
          saved = resolve;
        }),
    );
    mockApi.post.mockResolvedValue(undefined);
    renderPage();
    await openFiles();

    fireEvent.click(await screen.findByText(/a\.txt/));
    const editor = await screen.findByLabelText(t("files.editorLabel"));
    fireEvent.change(editor, { target: { value: "current\ntyped\n" } });
    fireEvent.click(screen.getByRole("button", { name: t("files.save") }));
    fireEvent.click(screen.getByRole("button", { name: t("files.history") }));
    fireEvent.click(
      await screen.findByRole("button", { name: t("files.history.rollback") }),
    );
    const confirm = screen.getByRole("button", {
      name: t("files.rollback.confirm"),
    });

    expect(confirm).toBeDisabled();
    fireEvent.click(confirm);
    expect(mockApi.post).not.toHaveBeenCalled();
    await act(async () => {
      saved(undefined);
    });
    await waitFor(() => expect(confirm).toBeEnabled());
  });

  it("shows a not-previewable message for a binary version", async () => {
    mockApi.get.mockImplementation((path: string) => {
      if (path.includes("/files/version")) {
        return Promise.resolve({
          path: "a b.txt",
          // A leading NUL byte makes isProbablyText() classify it as binary.
          content_base64: encodeUtf8Base64("\u0000binary"),
        });
      }
      if (path.includes("/files/history")) {
        return Promise.resolve({ path: "a b.txt", versions: [version(VID1)] });
      }
      if (path.includes("/files?path=") && !path.includes("list=")) {
        return Promise.resolve({
          path: "a b.txt",
          content_base64: encodeUtf8Base64("current\n"),
        });
      }
      if (path.includes("/files?path=")) {
        return Promise.resolve(listing([{ name: "a b.txt", kind: "file" }]));
      }
      return Promise.resolve(server());
    });
    renderPage();
    await openFiles();

    fireEvent.click(await screen.findByText(/a b\.txt/));
    await screen.findByLabelText(t("files.editorLabel"));
    fireEvent.click(screen.getByRole("button", { name: t("files.history") }));

    fireEvent.click(
      await screen.findByText(versionDate(VID1).toLocaleString()),
    );

    expect(
      await screen.findByText(t("files.history.preview.binary")),
    ).toBeInTheDocument();
  });

  it("Escape closes only the rollback confirm, leaving the history drawer open", async () => {
    mockApi.get.mockImplementation((path: string) => {
      if (path.includes("/files/history")) {
        return Promise.resolve({ path: "a b.txt", versions: [version(VID1)] });
      }
      if (path.includes("/files?path=") && !path.includes("list=")) {
        return Promise.resolve({
          path: "a b.txt",
          content_base64: encodeUtf8Base64("hi\n"),
        });
      }
      if (path.includes("/files?path=")) {
        return Promise.resolve(listing([{ name: "a b.txt", kind: "file" }]));
      }
      return Promise.resolve(server());
    });
    renderPage();
    await openFiles();

    fireEvent.click(await screen.findByText(/a b\.txt/));
    await screen.findByLabelText(t("files.editorLabel"));
    fireEvent.click(screen.getByRole("button", { name: t("files.history") }));
    await screen.findByText(versionDate(VID1).toLocaleString());

    fireEvent.click(
      screen.getByRole("button", { name: t("files.history.rollback") }),
    );
    expect(
      screen.getByRole("button", { name: t("files.rollback.confirm") }),
    ).toBeInTheDocument();

    // One Escape closes only the topmost dialog, the confirm.
    fireEvent.keyDown(document, { key: "Escape" });
    expect(
      screen.queryByRole("button", { name: t("files.rollback.confirm") }),
    ).not.toBeInTheDocument();
    expect(screen.getByText(t("files.history.hintRows"))).toBeInTheDocument();
  });

  it("hides the History button without file:history", async () => {
    mockCan = (code) => code !== "file:history";
    mockApi.get.mockImplementation((path: string) => {
      if (path.includes("/files?path=") && !path.includes("list=")) {
        return Promise.resolve({
          path: "a.txt",
          content_base64: encodeUtf8Base64("hi\n"),
        });
      }
      if (path.includes("/files?path=")) {
        return Promise.resolve(listing([{ name: "a.txt", kind: "file" }]));
      }
      return Promise.resolve(server());
    });
    renderPage();
    await openFiles();

    fireEvent.click(await screen.findByText(/a\.txt/));
    await screen.findByLabelText(t("files.editorLabel"));
    expect(
      screen.queryByRole("button", { name: t("files.history") }),
    ).not.toBeInTheDocument();
  });

  it("omits the rollback button without file:rollback", async () => {
    mockCan = (code) => code !== "file:rollback";
    mockApi.get.mockImplementation((path: string) => {
      if (path.includes("/files/history")) {
        return Promise.resolve({ path: "a.txt", versions: [version(VID1)] });
      }
      if (path.includes("/files?path=") && !path.includes("list=")) {
        return Promise.resolve({
          path: "a.txt",
          content_base64: encodeUtf8Base64("hi\n"),
        });
      }
      if (path.includes("/files?path=")) {
        return Promise.resolve(listing([{ name: "a.txt", kind: "file" }]));
      }
      return Promise.resolve(server());
    });
    renderPage();
    await openFiles();

    fireEvent.click(await screen.findByText(/a\.txt/));
    await screen.findByLabelText(t("files.editorLabel"));
    fireEvent.click(screen.getByRole("button", { name: t("files.history") }));
    await screen.findByText(versionDate(VID1).toLocaleString());

    expect(
      screen.queryByRole("button", { name: t("files.history.rollback") }),
    ).not.toBeInTheDocument();
  });

  async function openRollbackConfirm(srv: Record<string, unknown> = {}) {
    mockApi.get.mockImplementation((path: string) => {
      if (path.includes("/files/history")) {
        return Promise.resolve({ path: "a.txt", versions: [version(VID1)] });
      }
      if (path.includes("/files?path=") && !path.includes("list=")) {
        return Promise.resolve({
          path: "a.txt",
          content_base64: encodeUtf8Base64("hi\n"),
        });
      }
      if (path.includes("/files?path=")) {
        return Promise.resolve(listing([{ name: "a.txt", kind: "file" }]));
      }
      return Promise.resolve(server(srv));
    });
    renderPage();
    await openFiles();

    fireEvent.click(await screen.findByText(/a\.txt/));
    await screen.findByLabelText(t("files.editorLabel"));
    fireEvent.click(screen.getByRole("button", { name: t("files.history") }));
    await screen.findByText(versionDate(VID1).toLocaleString());
    fireEvent.click(
      screen.getByRole("button", { name: t("files.history.rollback") }),
    );
    return screen.getByRole("button", { name: t("files.rollback.confirm") });
  }

  // A rollback republishes the at-rest copy, so the API refuses it 409
  // server_not_stopped while the server is not at rest. The confirm is held
  // with the rollback's own reason, as it is held with the release reason while
  // a stop's Worker still holds the server.
  it.each([
    [
      "running",
      {
        observed_state: "running",
        desired_state: "running",
        assigned_worker_id: "worker-a",
      },
    ],
    [
      "stopping",
      {
        observed_state: "stopping",
        desired_state: "stopped",
        assigned_worker_id: "worker-a",
      },
    ],
    [
      "stopped under a running intent",
      { observed_state: "stopped", desired_state: "running" },
    ],
  ])(
    "holds the rollback confirm with the stop reason while %s (#4147)",
    async (_label, srv) => {
      const confirm = await openRollbackConfirm(srv);

      expect(confirm).toBeDisabled();
      expect(confirm).toHaveAccessibleDescription(
        t("files.error.rollbackServerMustBeStopped"),
      );
    },
  );

  // The gate reads the cached state, so a start can race past it. The API's 409
  // then names the rollback, not the tab's neutral stop reason.
  it("names the rollback when the API refuses it server_not_stopped (#4147)", async () => {
    mockApi.post.mockRejectedValue(
      new ApiError(409, { reason: "server_not_stopped" }),
    );
    fireEvent.click(await openRollbackConfirm());

    expect(
      await screen.findByText(t("files.error.rollbackServerMustBeStopped")),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(t("files.error.notStopped")),
    ).not.toBeInTheDocument();
  });

  // Any other refusal is the tab's to present: a rollback refused while a
  // stop's Worker still holds the server names the release.
  it("toasts the tab's message for any other rollback refusal (#4183)", async () => {
    mockApi.post.mockRejectedValue(
      new ApiError(409, { reason: "server_assigned" }),
    );
    fireEvent.click(await openRollbackConfirm());

    expect(
      await screen.findByText(t("common.serverAssigned")),
    ).toBeInTheDocument();
  });
});

describe("ServerFilesTab history diff view (#4989)", () => {
  // The drawer's reads for a.txt: the history, each version's content by id,
  // and the current file.
  function mockHistory(
    versions: FileVersion[],
    contents: Record<string, string>,
    current: string,
  ) {
    mockApi.get.mockImplementation((path: string) => {
      if (path.includes("/files/version")) {
        const id = path.split("version_id=")[1];
        return Promise.resolve({
          path: "a.txt",
          content_base64: encodeUtf8Base64(contents[id]),
        });
      }
      if (path.includes("/files/history")) {
        return Promise.resolve({ path: "a.txt", versions });
      }
      if (path.includes("/files?path=") && !path.includes("list=")) {
        return Promise.resolve({
          path: "a.txt",
          content_base64: encodeUtf8Base64(current),
        });
      }
      if (path.includes("/files?path=")) {
        return Promise.resolve(listing([{ name: "a.txt", kind: "file" }]));
      }
      return Promise.resolve(server());
    });
  }

  // Opens "Show changes" on the drawer's row `row` and returns its dialog.
  async function showChanges(row: number) {
    renderPage();
    await openFiles();
    fireEvent.click(await screen.findByText(/a\.txt/));
    await screen.findByLabelText(t("files.editorLabel"));
    fireEvent.click(screen.getByRole("button", { name: t("files.history") }));
    const drawer = await screen.findByRole("dialog", {
      name: t("files.history.title"),
    });
    const showChanges = await within(drawer).findAllByRole("button", {
      name: t("files.history.showChanges"),
    });
    fireEvent.click(showChanges[row]);
    const dialogs = await screen.findAllByRole("dialog");
    return dialogs[dialogs.length - 1];
  }

  it("shows the lines a change removed and added, up to the next version or the current file", async () => {
    mockHistory(
      [version(VID2), version(VID1)],
      { [VID1]: "alpha\nbeta\ngamma\n", [VID2]: "alpha\nBETA\ngamma\n" },
      "alpha\nBETA\ngamma\ndelta\n",
    );
    const older = await showChanges(1);
    expect(older).toHaveAccessibleName(
      t("files.history.diff.titleToVersion", {
        from: versionDate(VID1).toLocaleString(),
        to: versionDate(VID2).toLocaleString(),
      }),
    );
    expect(await within(older).findByText("-beta")).toBeInTheDocument();
    expect(within(older).getByText("+BETA")).toBeInTheDocument();
    expect(within(older).queryByText("+delta")).not.toBeInTheDocument();
    fireEvent.click(
      within(older).getByRole("button", {
        name: t("files.history.diff.close"),
      }),
    );

    const drawer = screen.getByRole("dialog", {
      name: t("files.history.title"),
    });
    fireEvent.click(
      within(drawer).getAllByRole("button", {
        name: t("files.history.showChanges"),
      })[0],
    );
    const newest = await screen.findByRole("dialog", {
      name: t("files.history.diff.titleToCurrent", {
        from: versionDate(VID2).toLocaleString(),
      }),
    });
    expect(await within(newest).findByText("+delta")).toBeInTheDocument();
    expect(within(newest).queryByText("-beta")).not.toBeInTheDocument();
  });

  it.each([
    ["this version", 1, 0],
    ["the next version", 0, 1],
  ])(
    "reads nothing and says too large when %s is over the edit cap",
    async (_side, olderExtra, newerExtra) => {
      const olderSize = MAX_EDIT_BYTES + olderExtra;
      const newerSize = MAX_EDIT_BYTES + newerExtra;
      mockHistory(
        [
          version(VID2, { size: newerSize }),
          version(VID1, { size: olderSize }),
        ],
        {},
        "current\n",
      );
      const dialog = await showChanges(1);

      expect(
        await within(dialog).findByText(
          t("files.history.diff.tooLarge", {
            limit: humanizeBytes(MAX_EDIT_BYTES),
          }),
        ),
      ).toBeInTheDocument();
      expect(
        within(dialog).getByText(
          t("files.history.diff.sizes", {
            before: humanizeBytes(olderSize),
            after: humanizeBytes(newerSize),
          }),
        ),
      ).toBeInTheDocument();
      expect(mockApi.get).not.toHaveBeenCalledWith(
        expect.stringContaining("/files/version"),
        expect.anything(),
      );
    },
  );

  it("says binary with both sizes, and shows no lines, when a side is binary", async () => {
    mockHistory(
      [version(VID1, { size: 7 })],
      { [VID1]: "\u0000binary" },
      "current\n",
    );
    const dialog = await showChanges(0);

    expect(
      await within(dialog).findByText(t("files.history.diff.binary")),
    ).toBeInTheDocument();
    expect(
      within(dialog).getByText(
        t("files.history.diff.sizes", {
          before: humanizeBytes(7),
          after: humanizeBytes(8),
        }),
      ),
    ).toBeInTheDocument();
    expect(within(dialog).queryByText("+current")).not.toBeInTheDocument();
  });

  it("says too different when the edit bound is reached", async () => {
    // Every line differs, so the edit length is twice the line count.
    const lines = MAX_DIFF_EDIT_LENGTH / 2 + 1;
    const text = (word: string) =>
      Array.from({ length: lines }, (_, i) => `${word} ${i}\n`).join("");
    mockHistory([version(VID1)], { [VID1]: text("old") }, text("new"));
    const dialog = await showChanges(0);

    expect(
      await within(dialog).findByText(t("files.history.diff.tooDifferent")),
    ).toBeInTheDocument();
    expect(within(dialog).queryByText("+new 0")).not.toBeInTheDocument();
  });

  it("says No differences when both sides are the same", async () => {
    mockHistory([version(VID1)], { [VID1]: "same\n" }, "same\n");
    const dialog = await showChanges(0);

    expect(
      await within(dialog).findByText(t("files.history.diff.identical")),
    ).toBeInTheDocument();
  });

  it("says only the bytes differ when a change drops a byte order mark", async () => {
    // The charset rule leaves the BOM out of the text, so the two are equal.
    mockHistory([version(VID1)], { [VID1]: "﻿key: 1\n" }, "key: 1\n");
    const dialog = await showChanges(0);

    expect(
      await within(dialog).findByText(t("files.history.diff.bytesOnly")),
    ).toBeInTheDocument();
    expect(
      within(dialog).queryByText(t("files.history.diff.identical")),
    ).not.toBeInTheDocument();
  });
});

describe("ServerFilesTab running notice", () => {
  it("shows the live-working-set notice when the server is running", async () => {
    routeGet({
      detail: server({ observed_state: "running", desired_state: "running" }),
      list: listing([]),
    });
    renderPage();
    await openFiles();

    act(() => undefined);
    expect(
      await screen.findByText(t("files.runningNotice")),
    ).toBeInTheDocument();
  });

  it("disables the viewer's download while the server is running (#3396)", async () => {
    routeGet({
      detail: server({ observed_state: "running", desired_state: "running" }),
      list: listing([{ name: "notes.txt", kind: "file" }]),
      content: {
        path: "notes.txt",
        content_base64: encodeUtf8Base64("hello\n"),
      },
    });
    renderPage();
    await openFiles();
    fireEvent.click(await screen.findByText(/notes\.txt/));

    // The download API is at-rest only.
    const downloadButton = await screen.findByRole("button", {
      name: t("files.download"),
    });
    expect(downloadButton).toBeDisabled();
    expect(downloadButton).toHaveAttribute(
      "title",
      t("files.error.notStopped"),
    );
  });

  // The notice names every action the tab gates while the server is not at
  // rest, not only upload and folder creation. Editing is not one: a save
  // applies to the running server.
  it.each([
    ["uploading", /\buploading\b/i, /アップロード/],
    ["downloading", /\bdownloading\b/i, /ダウンロード/],
    ["creating folders", /\bcreating folders\b/i, /フォルダの作成/],
    ["renaming", /\brenaming\b/i, /名前の変更/],
    ["moving", /\bmoving\b/i, /移動/],
    ["deleting", /\bdeleting\b/i, /削除/],
    ["extracting", /\bextracting\b/i, /展開/],
    ["pasting", /\bpasting\b/i, /貼り付け/],
    ["rolling back", /\brolling back\b/i, /ロールバック/],
  ])(
    "names %s as needing a stop in the running notice (#4183)",
    (_label, enPattern, jaPattern) => {
      expect(en["files.runningNotice"]).toMatch(enPattern);
      expect(ja["files.runningNotice"]).toMatch(jaPattern);
    },
  );

  // The notice shows whenever the server is not at rest, stopping, starting and
  // stopped under a running intent included, and a save applies live only to a
  // running server, so the live-edit clause is conditional.
  it("conditions the running notice's live-edit clause on a running server (#4183)", () => {
    expect(en["files.runningNotice"]).toMatch(
      /^While the server is running, file edits apply to it immediately\. /,
    );
    expect(ja["files.runningNotice"]).toMatch(
      /^サーバーの稼働中は、ファイルの編集が即座に反映されます。/,
    );
  });

  // The stop reason is shown for downloads too, so it names no action: the
  // sibling tabs' action-neutral wording.
  it("words the stop reason without naming an action (#4183)", () => {
    expect(en["files.error.notStopped"]).toBe(
      "The server must be stopped for this operation.",
    );
    expect(ja["files.error.notStopped"]).toBe(
      "この操作にはサーバーの停止が必要です。",
    );
  });
});

describe("ServerFilesTab viewer read errors (#3361)", () => {
  // Rendered with the app's own query client, so its retry policy is the one
  // under test: the message appears only once the query has stopped retrying.
  const contentGets = () =>
    mockApi.get.mock.calls.filter(
      ([path]) =>
        (path as string).includes("/files?path=") &&
        !(path as string).includes("list="),
    );

  it.each([
    [
      "a special file",
      new ApiError(422, { reason: "invalid_path" }),
      "files.error.invalidPath",
    ],
    [
      "a symlink",
      new ApiError(422, { reason: "symlink_refused" }),
      "files.error.symlinkRefused",
    ],
    [
      "a directory",
      new ApiError(422, { reason: "is_a_directory" }),
      "files.error.isDirectory",
    ],
    [
      "an oversized file",
      new ApiError(413, { reason: "file_too_large" }),
      "files.error.readTooLarge",
    ],
    [
      "a server in transition",
      new ApiError(409, { reason: "server_unsettled" }),
      "files.error.readUnsettled",
    ],
    [
      "a missing file",
      new ApiError(404, { reason: "not_found" }),
      "files.error.notFound",
    ],
  ] as const)(
    "shows the specific message for %s after a single fetch",
    async (_name, error, key) => {
      mockApi.get.mockImplementation((path: string) => {
        if (path.includes("/files?path=") && !path.includes("list=")) {
          return Promise.reject(error);
        }
        if (path.includes("/files?path=")) {
          return Promise.resolve(listing([{ name: "data.bin", kind: "file" }]));
        }
        return Promise.resolve(server());
      });
      renderPage(undefined, createQueryClient());
      await openFiles();

      fireEvent.click(await screen.findByText(/data\.bin/));

      expect(await screen.findByText(t(key))).toBeInTheDocument();
      expect(screen.queryByText(t("files.openError"))).not.toBeInTheDocument();
      expect(contentGets()).toHaveLength(1);
    },
  );

  // A stopped server's read is capped at 4 MiB too, so stopping the server
  // opens nothing: the message points to the download instead. The read is sent
  // whatever size the listing shows, and its 413 decides.
  it("points a stopped server's file over 4 MiB to its download, in en and ja (#5044)", async () => {
    mockApi.get.mockImplementation((path: string) => {
      if (path.includes("/files?path=") && !path.includes("list=")) {
        return Promise.reject(new ApiError(413, { reason: "file_too_large" }));
      }
      if (path.includes("/files?path=")) {
        return Promise.resolve(
          listing([
            { name: "data.bin", kind: "file", size: MAX_EDIT_BYTES + 1 },
          ]),
        );
      }
      return Promise.resolve(server());
    });
    renderPage(undefined, createQueryClient());
    await openFiles();

    fireEvent.click(await screen.findByText(/data\.bin/));

    expect(
      await screen.findByText(t("files.error.readTooLarge")),
    ).toBeInTheDocument();
    expect(contentGets()).toHaveLength(1);
    expect(en["files.error.readTooLarge"]).toMatch(/\bDownload it\b/);
    expect(en["files.error.readTooLarge"]).not.toMatch(/\bStop the server\b/);
    expect(ja["files.error.readTooLarge"]).toMatch(/ダウンロード/);
    expect(ja["files.error.readTooLarge"]).not.toMatch(/停止/);
  });

  // The viewer's head stays above the hint: its History is the way to the
  // versions that can undo the change that made the file too large.
  it("opens the History of a file over 4 MiB (#5044)", async () => {
    mockApi.get.mockImplementation((path: string) => {
      if (path.includes("/files/history")) {
        return Promise.resolve({ path: "data.bin", versions: [version(VID1)] });
      }
      if (path.includes("/files?path=") && !path.includes("list=")) {
        return Promise.reject(new ApiError(413, { reason: "file_too_large" }));
      }
      if (path.includes("/files?path=")) {
        return Promise.resolve(listing([{ name: "data.bin", kind: "file" }]));
      }
      return Promise.resolve(server());
    });
    renderPage(undefined, createQueryClient());
    await openFiles();

    fireEvent.click(await screen.findByText(/data\.bin/));
    await screen.findByText(t("files.error.readTooLarge"));
    fireEvent.click(screen.getByRole("button", { name: t("files.history") }));

    expect(
      await screen.findByText(versionDate(VID1).toLocaleString()),
    ).toBeInTheDocument();
  });

  it("routes a 403 read through onForbidden and keeps the open message", async () => {
    mockApi.get.mockImplementation((path: string) => {
      if (path.includes("/files?path=") && !path.includes("list=")) {
        return Promise.reject(
          new ApiError(403, { reason: "forbidden", permission: "file:read" }),
        );
      }
      if (path.includes("/files?path=")) {
        return Promise.resolve(listing([{ name: "data.bin", kind: "file" }]));
      }
      return Promise.resolve(server());
    });
    renderPage();
    await openFiles();

    fireEvent.click(await screen.findByText(/data\.bin/));

    expect(await screen.findByText(t("files.openError"))).toBeInTheDocument();
    expect(
      await screen.findByText(
        t("permissions.deniedNamed", { permission: "file:read" }),
      ),
    ).toBeInTheDocument();
  });
});

describe("ServerFilesTab error presentation glue", () => {
  it("keeps the edit and names the change in progress when a save hits server_busy (#3361)", async () => {
    routeGet({
      detail: server(),
      list: listing([{ name: "server.properties", kind: "file" }]),
      content: {
        path: "server.properties",
        content_base64: encodeUtf8Base64("motd=hello\n"),
      },
    });
    mockApi.put.mockRejectedValue(new ApiError(409, { reason: "server_busy" }));
    renderPage(undefined, createQueryClient());
    await openFiles();

    fireEvent.click(await screen.findByText(/server\.properties/));
    const editor = (await screen.findByLabelText(
      t("files.editorLabel"),
    )) as HTMLTextAreaElement;
    fireEvent.change(editor, { target: { value: "motd=edited\n" } });
    fireEvent.click(screen.getByRole("button", { name: t("files.save") }));

    expect(
      await screen.findByText(t("files.error.serverBusy")),
    ).toBeInTheDocument();
    // Not retried behind the user's back; the draft stays for a manual retry.
    expect(mockApi.put).toHaveBeenCalledTimes(1);
    expect(editor.value).toBe("motd=edited\n");
    expect(screen.getByRole("button", { name: t("files.save") })).toBeEnabled();
  });

  it("names the platform-managed key a refused save would change (#2790)", async () => {
    // The 422 carries the offending key in a `key` extension member, and the
    // toast names it, so the user knows which line to revert.
    routeGet({
      detail: server(),
      list: listing([{ name: "server.properties", kind: "file" }]),
      content: {
        path: "server.properties",
        content_base64: encodeUtf8Base64("motd=hello\n"),
      },
    });
    mockApi.put.mockRejectedValue(
      new ApiError(422, {
        reason: "platform_managed_key",
        key: "rcon.password",
      }),
    );
    renderPage();
    await openFiles();

    fireEvent.click(await screen.findByText(/server\.properties/));
    const editor = await screen.findByLabelText(t("files.editorLabel"));
    fireEvent.change(editor, { target: { value: "rcon.password=hunter2\n" } });
    fireEvent.click(screen.getByRole("button", { name: t("files.save") }));

    expect(
      await screen.findByText(
        t("files.error.platformManagedKey", { key: "rcon.password" }),
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(t("files.error.invalidInput")),
    ).not.toBeInTheDocument();
  });

  // A proxy's own error page, such as the tunnel's 524, and a lost connection.
  it.each([
    [524, 9, "files.error.extractNoAnswer"],
    [0, 9, "files.error.extractNoAnswer"],
    // Cut off before the whole archive was sent, so nothing was extracted.
    [0, 5, "files.error.generic"],
  ] as const)(
    "answers an extract that ends in status %s after %s of 9 bytes with %s (#5823)",
    async (status, sent, key) => {
      routeGet({
        detail: server(),
        list: listing([{ name: "world.zip", kind: "file" }]),
      });
      mockPostFormWithProgress.mockImplementation(
        async (_url: string, _form: FormData, onProgress: UploadProgress) => {
          onProgress(sent, 9);
          throw new ApiError(status, undefined);
        },
      );
      renderPage();
      await openFiles();

      fireEvent.contextMenu(await screen.findByText(/world\.zip/));
      fireEvent.click(
        screen.getByRole("menuitem", {
          name: t("files.contextMenu.extractHere"),
        }),
      );

      expect(await screen.findByText(t(key))).toBeInTheDocument();
    },
  );

  it("shows the API's detail under the invalid-archive message (#3892)", async () => {
    // A refused extract can name the header limit it hit in its `detail`, which
    // the fixed message cannot, so the toast shows the API's own English words.
    const detail = "more than 1048576 bytes of headers before a member";
    routeGet({
      detail: server(),
      list: listing([{ name: "world.zip", kind: "file" }]),
    });
    mockPostFormWithProgress.mockRejectedValue(
      new ApiError(422, { reason: "invalid_archive", detail }),
    );
    renderPage();
    await openFiles();

    fireEvent.contextMenu(await screen.findByText(/world\.zip/));
    fireEvent.click(
      screen.getByRole("menuitem", {
        name: t("files.contextMenu.extractHere"),
      }),
    );

    const message = await screen.findByText(t("files.error.invalidArchive"));
    const [url] = mockPostFormWithProgress.mock.calls[0];
    expect(url).toBe(`${FILES_BASE}/upload?path=&extract=true`);
    const shown = screen.getByText(detail);
    expect(shown).toHaveAttribute("lang", "en");
    expect(message.closest("[role='alert']")).toContainElement(shown);
    expect(
      message.compareDocumentPosition(shown) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).not.toBe(0);
  });
});

describe("ServerFilesTab refused existing name", () => {
  it("asks for a rename when a save is refused for the file's own name (#3973)", async () => {
    routeGet({
      detail: server(),
      list: listing([{ name: "a\\b.txt", kind: "file" }]),
      content: { path: "a\\b.txt", content_base64: encodeUtf8Base64("x\n") },
    });
    mockApi.put.mockRejectedValue(
      new ApiError(422, { reason: "invalid_name_character" }),
    );
    renderPage();
    await openFiles();

    fireEvent.click(await screen.findByText(/a\\b\.txt/));
    const editor = await screen.findByLabelText(t("files.editorLabel"));
    fireEvent.change(editor, { target: { value: "y\n" } });
    fireEvent.click(screen.getByRole("button", { name: t("files.save") }));

    expect(
      await screen.findByText(t("files.error.nameNoLongerAllowed")),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(t("files.error.invalidNameCharacter")),
    ).not.toBeInTheDocument();
  });
});

describe("ServerFilesTab protected content flow", () => {
  it("shows a redirect notice with a link to #plugins on content_dir_protected (paper)", async () => {
    routeGet({
      detail: server({ server_type: "paper" }),
      list: listing([{ name: "a.txt", kind: "file" }]),
    });
    mockPostFormWithProgress.mockRejectedValue(
      new ApiError(409, { reason: "content_dir_protected" }),
    );
    renderPage();
    await openFiles();
    await screen.findByText(/a\.txt/);

    const row = screen.getByText(/a\.txt/).closest("li") as HTMLElement;
    fireEvent.contextMenu(row, { clientX: 100, clientY: 200 });
    fireEvent.click(
      screen.getByRole("menuitem", { name: t("files.contextMenu.upload") }),
    );
    const fileInput = screen.getByLabelText(t("files.contextMenu.upload"));
    const file = new File(["x"], "test.jar");
    fireEvent.change(fileInput, { target: { files: [file] } });

    const notice = await screen.findByRole("alert");
    expect(notice).toHaveTextContent(t("serverDetail.tab.plugins"));
    const link = notice.querySelector("a[href$='#plugins']");
    expect(link).toBeInTheDocument();
    expect(link).toHaveTextContent(t("serverDetail.tab.plugins"));
  });

  it("shows the mods tab noun in the redirect notice for a fabric server", async () => {
    routeGet({
      detail: server({ server_type: "fabric" }),
      list: listing([{ name: "a.txt", kind: "file" }]),
    });
    mockPostFormWithProgress.mockRejectedValue(
      new ApiError(409, { reason: "content_dir_protected" }),
    );
    renderPage();
    await openFiles();
    await screen.findByText(/a\.txt/);

    const row = screen.getByText(/a\.txt/).closest("li") as HTMLElement;
    fireEvent.contextMenu(row, { clientX: 100, clientY: 200 });
    fireEvent.click(
      screen.getByRole("menuitem", { name: t("files.contextMenu.upload") }),
    );
    const fileInput = screen.getByLabelText(t("files.contextMenu.upload"));
    const file = new File(["x"], "test.jar");
    fireEvent.change(fileInput, { target: { files: [file] } });

    const notice = await screen.findByRole("alert");
    expect(notice).toHaveTextContent(t("serverDetail.tab.mods"));
  });
});

// Replicates two behaviors of the browser's DataTransfer:
// 1. items/files are cleared after the synchronous event handler (seal()).
// 2. getAsFile() returns null after webkitGetAsEntry() on the same item.
class MockDataTransfer {
  private _items: Array<{
    kind: string;
    type: string;
    file: File;
    entryConsumed: boolean;
    entry: {
      isDirectory: boolean;
      isFile: boolean;
      name: string;
      createReader?: () => {
        readEntries: (cb: (entries: unknown[]) => void) => void;
      };
    } | null;
  }> = [];
  private _sealed = false;
  types: string[] = ["Files"];

  addFile(
    file: File,
    entry?: {
      isDirectory: boolean;
      isFile: boolean;
      name: string;
      createReader?: () => {
        readEntries: (cb: (entries: unknown[]) => void) => void;
      };
    },
  ) {
    this._items.push({
      kind: "file",
      type: file.type,
      file,
      entryConsumed: false,
      entry: entry ?? null,
    });
  }

  get items() {
    if (this._sealed) return [];
    return this._items.map((item) => ({
      kind: item.kind,
      type: item.type,
      getAsFile: () => {
        if (item.entryConsumed) return null;
        return this._sealed ? null : item.file;
      },
      webkitGetAsEntry: () => {
        item.entryConsumed = true;
        return item.entry;
      },
    }));
  }

  get files() {
    if (this._sealed) return [];
    return this._items.map((i) => i.file);
  }

  // Files from the computer carry no data of the tab's own move drag.
  getData() {
    return "";
  }

  /** Simulate browser clearing DataTransfer after sync handler completes. */
  seal() {
    this._sealed = true;
  }
}

describe("ServerFilesTab drag-and-drop upload", () => {
  function dataTransfer(files: File[]): MockDataTransfer {
    const dt = new MockDataTransfer();
    for (const f of files) {
      dt.addFile(f, { isDirectory: false, isFile: true, name: f.name });
    }
    if (files.length === 0) dt.types = [];
    return dt;
  }

  it("shows a drop zone overlay when files are dragged over the listing", async () => {
    routeGet({ detail: server(), list: listing([]) });
    renderPage();
    await openFiles();
    await screen.findByText(t("files.empty"));

    const tree = document.querySelector(".file-tree") as HTMLElement;
    fireEvent.dragEnter(tree, { dataTransfer: dataTransfer([]) });

    expect(screen.getByText(t("files.dropZone"))).toBeInTheDocument();
  });

  it("uploads a dropped file to the current directory", async () => {
    routeGet({ detail: server(), list: listing([]) });
    mockPostFormWithProgress.mockResolvedValue(undefined);
    renderPage();
    await openFiles();
    await screen.findByText(t("files.empty"));

    const tree = document.querySelector(".file-tree") as HTMLElement;
    const file = new File(["hello"], "readme.txt");
    fireEvent.drop(tree, { dataTransfer: dataTransfer([file]) });

    await waitFor(() => expect(mockPostFormWithProgress).toHaveBeenCalled());
    const [url, form] = mockPostFormWithProgress.mock.calls[0];
    expect(url).toBe(`${FILES_BASE}/upload?path=&extract=false`);
    expect((form as FormData).get("file")).toBe(file);
  });

  it("uploads a file dropped on a folder's row to the folder on screen, and closes the overlay (#5593)", async () => {
    routeGet({
      detail: server(),
      list: listing([{ name: "world", kind: "directory" }]),
    });
    mockPostFormWithProgress.mockResolvedValue(undefined);
    renderPage();
    await openFiles();
    const row = await screen.findByText("world");

    const file = new File(["hello"], "readme.txt");
    fireEvent.dragEnter(row, { dataTransfer: dataTransfer([file]) });
    expect(screen.getByText(t("files.dropZone"))).toBeInTheDocument();
    fireEvent.drop(row, { dataTransfer: dataTransfer([file]) });

    expect(screen.queryByText(t("files.dropZone"))).toBeNull();
    await waitFor(() => expect(mockPostFormWithProgress).toHaveBeenCalled());
    expect(mockPostFormWithProgress.mock.calls[0][0]).toBe(
      `${FILES_BASE}/upload?path=&extract=false`,
    );
  });

  it("does not show overlay or upload when canEdit is false", async () => {
    mockCan = (code) => code !== "file:edit";
    routeGet({
      detail: server(),
      list: listing([{ name: "a.txt", kind: "file" }]),
    });
    renderPage();
    await openFiles();
    await screen.findByText(/a\.txt/);

    const tree = document.querySelector(".file-tree") as HTMLElement;
    fireEvent.dragEnter(tree, { dataTransfer: dataTransfer([]) });
    expect(screen.queryByText(t("files.dropZone"))).not.toBeInTheDocument();

    const file = new File(["x"], "bad.txt");
    fireEvent.drop(tree, { dataTransfer: dataTransfer([file]) });
    expect(mockPostFormWithProgress).not.toHaveBeenCalled();
  });

  it("does not show overlay or upload when server is running", async () => {
    routeGet({
      detail: server({ observed_state: "running", desired_state: "running" }),
      list: listing([]),
    });
    renderPage();
    await openFiles();
    await screen.findByText(t("files.runningNotice"));

    const tree = document.querySelector(".file-tree") as HTMLElement;
    fireEvent.dragEnter(tree, { dataTransfer: dataTransfer([]) });
    expect(screen.queryByText(t("files.dropZone"))).not.toBeInTheDocument();

    const file = new File(["x"], "bad.txt");
    fireEvent.drop(tree, { dataTransfer: dataTransfer([file]) });
    expect(mockPostFormWithProgress).not.toHaveBeenCalled();
  });

  it("uses extract=false for dropped .zip files", async () => {
    routeGet({ detail: server(), list: listing([]) });
    mockPostFormWithProgress.mockResolvedValue(undefined);
    renderPage();
    await openFiles();
    await screen.findByText(t("files.empty"));

    const tree = document.querySelector(".file-tree") as HTMLElement;
    const file = new File(["pk"], "world.zip");
    fireEvent.drop(tree, { dataTransfer: dataTransfer([file]) });

    await waitFor(() => expect(mockPostFormWithProgress).toHaveBeenCalled());
    const [url] = mockPostFormWithProgress.mock.calls[0];
    expect(url).toBe(`${FILES_BASE}/upload?path=&extract=false`);
  });

  it("uploads files from a dropped folder", async () => {
    routeGet({ detail: server(), list: listing([]) });
    mockApi.post.mockResolvedValue(undefined);
    mockPostFormWithProgress.mockResolvedValue(undefined);
    renderPage();
    await openFiles();
    await screen.findByText(t("files.empty"));

    const tree = document.querySelector(".file-tree") as HTMLElement;
    // A folder drop: webkitGetAsEntry returns a directory entry whose
    // createReader() yields one file.
    const innerFile = new File(["hello"], "readme.txt");
    const folderDt = new MockDataTransfer();
    folderDt.addFile(new File([], ""), {
      isFile: false,
      isDirectory: true,
      name: "my-folder",
      createReader: () => {
        let read = false;
        return {
          readEntries: (cb: (entries: unknown[]) => void) => {
            if (!read) {
              read = true;
              cb([
                {
                  isFile: true,
                  isDirectory: false,
                  name: "readme.txt",
                  file: (resolve: (f: File) => void) => resolve(innerFile),
                },
              ]);
            } else {
              cb([]);
            }
          },
        };
      },
    });

    fireEvent.drop(tree, { dataTransfer: folderDt });

    await waitFor(() =>
      expect(mockApi.post).toHaveBeenCalledWith(
        expect.stringContaining("directories?path=my-folder"),
      ),
    );
    await waitFor(() => expect(mockPostFormWithProgress).toHaveBeenCalled());
    const [url] = mockPostFormWithProgress.mock.calls[0];
    expect(url).toBe(`${FILES_BASE}/upload?path=my-folder&extract=false`);
  });

  it("shows preparing indicator immediately on drop before upload starts", async () => {
    routeGet({ detail: server(), list: listing([]) });
    // Hold the upload, so the preparing line can be seen.
    let resolveUpload: (() => void) | undefined;
    mockPostFormWithProgress.mockImplementation(
      () =>
        new Promise<void>((resolve) => {
          resolveUpload = resolve;
        }),
    );
    renderPage();
    await openFiles();
    await screen.findByText(t("files.empty"));

    const tree = document.querySelector(".file-tree") as HTMLElement;
    const file = new File(["hello"], "readme.txt");
    fireEvent.drop(tree, { dataTransfer: dataTransfer([file]) });

    await waitFor(() =>
      expect(screen.getByText(t("files.upload.preparing"))).toBeInTheDocument(),
    );

    await waitFor(() => expect(resolveUpload).toBeDefined());
    resolveUpload?.();
    await waitFor(() =>
      expect(
        screen.queryByText(t("files.upload.preparing")),
      ).not.toBeInTheDocument(),
    );
  });

  it("collects files synchronously before DataTransfer is cleared", async () => {
    routeGet({ detail: server(), list: listing([]) });
    mockPostFormWithProgress.mockResolvedValue(undefined);
    renderPage();
    await openFiles();
    await screen.findByText(t("files.empty"));

    const tree = document.querySelector(".file-tree") as HTMLElement;
    const dt = new MockDataTransfer();
    dt.addFile(new File(["content"], "test.txt", { type: "text/plain" }), {
      isDirectory: false,
      isFile: true,
      name: "test.txt",
    });

    // Seal the DataTransfer after the synchronous event handler completes,
    // replicating browser behavior where items/files are cleared post-tick.
    fireEvent.drop(tree, { dataTransfer: dt });
    dt.seal();

    await waitFor(() => expect(mockPostFormWithProgress).toHaveBeenCalled());
    const [url, form] = mockPostFormWithProgress.mock.calls[0];
    expect(url).toBe(`${FILES_BASE}/upload?path=&extract=false`);
    expect((form as FormData).get("file")).toBeTruthy();
  });

  it("excludes oversized files from the progress denominator", async () => {
    routeGet({ detail: server(), list: listing([]) });
    // The upload reports its full size, then stays pending so the bar stays
    // visible.
    let resolveUpload: (() => void) | undefined;
    mockPostFormWithProgress.mockImplementation(
      (_url: string, form: FormData, onProgress: (loaded: number) => void) => {
        const file = form.get("file") as File;
        onProgress(file.size);
        return new Promise<void>((resolve) => {
          resolveUpload = resolve;
        });
      },
    );
    renderPage();
    await openFiles();
    await screen.findByText(t("files.empty"));

    const tree = document.querySelector(".file-tree") as HTMLElement;
    const small = new File(["hello"], "small.txt");
    const big = new File(["x"], "huge.bin");
    // Fake the size to exceed the 512 MiB cap.
    Object.defineProperty(big, "size", { value: 600 * 1024 * 1024 });

    fireEvent.drop(tree, { dataTransfer: dataTransfer([small, big]) });

    // The progress bar should reach 100% because the oversized file's bytes
    // must not inflate the denominator.
    await waitFor(() => {
      const bar = screen.getByRole("progressbar");
      expect(bar).toHaveAttribute("aria-valuenow", "100");
    });

    expect(mockPostFormWithProgress).toHaveBeenCalledTimes(1);

    expect(screen.getByText(t("files.error.tooLarge"))).toBeInTheDocument();

    resolveUpload?.();
  });

  it("does not arm the progress bar when all dropped files are oversized", async () => {
    routeGet({ detail: server(), list: listing([]) });
    renderPage();
    await openFiles();
    await screen.findByText(t("files.empty"));

    const tree = document.querySelector(".file-tree") as HTMLElement;
    const big = new File(["x"], "huge.bin");
    Object.defineProperty(big, "size", { value: 600 * 1024 * 1024 });

    fireEvent.drop(tree, { dataTransfer: dataTransfer([big]) });

    // Let the handler pass its first yield, the preparing line's. Not in act(),
    // which flushes all pending async work, and so would hide a bar shown only
    // between two yields.
    await new Promise((r) => setTimeout(r, 0));

    // The oversized file is filtered out before the upload starts, so no bar
    // appears.
    expect(screen.queryByRole("progressbar")).not.toBeInTheDocument();

    expect(mockPostFormWithProgress).not.toHaveBeenCalled();

    await waitFor(() =>
      expect(screen.getByText(t("files.error.tooLarge"))).toBeInTheDocument(),
    );
  });

  type HeldRequest = {
    send: (loaded: number, total: number) => void;
    done: () => void;
    signal: AbortSignal;
  };
  // Hold each drop request until the test settles it; an abort rejects it as
  // the real client does.
  function holdRequests(): HeldRequest[] {
    const requests: HeldRequest[] = [];
    mockPostFormWithProgress.mockImplementation(
      (
        _url: string,
        _form: FormData,
        send: HeldRequest["send"],
        signal: AbortSignal,
      ) =>
        new Promise<void>((done, fail) => {
          signal.addEventListener("abort", () =>
            fail(new DOMException("The operation was aborted.", "AbortError")),
          );
          requests.push({ send, done, signal });
        }),
    );
    return requests;
  }

  // Cancel also stops the files not yet sent, so it stays until the last file's
  // body is sent. Past that the API stores the file anyway, so an abort would
  // only hide it.
  it.each([
    ["one file", () => [new File(["hello"], "a.txt")]],
    [
      "several files",
      () => [
        new File(["hello"], "a.txt"),
        new File(["hi"], "b.txt"),
        new File([], "c.txt"),
      ],
    ],
  ])(
    "offers Cancel on a drop of %s until the last body is sent (#5009)",
    async (_name, makeFiles) => {
      resetUploadProgress();
      routeGet({ detail: server(), list: listing([]) });
      const requests = holdRequests();
      renderPage();
      await openFiles();
      await screen.findByText(t("files.empty"));
      const files = makeFiles();
      fireEvent.drop(document.querySelector(".file-tree") as HTMLElement, {
        dataTransfer: dataTransfer(files),
      });
      const cancel = () =>
        screen.queryByRole("button", { name: t("common.cancel") });

      for (const [i, file] of files.entries()) {
        await waitFor(() => expect(requests).toHaveLength(i + 1));
        // A request's own count includes its form encoding.
        const body = file.size + 200;
        act(() => requests[i].send(body - 1, body));
        expect(cancel()).toBeInTheDocument();
        act(() => requests[i].send(body, body));
        if (i < files.length - 1) {
          expect(cancel()).toBeInTheDocument();
          await act(async () => requests[i].done());
        }
      }
      expect(screen.getByRole("progressbar")).toHaveAttribute(
        "aria-valuenow",
        "100",
      );
      expect(cancel()).toBeNull();

      await act(async () => requests[files.length - 1].done());
    },
  );

  // The files before the cancelled one are stored, so the list shows them.
  it("lists the files a cancelled drop already stored (#5009)", async () => {
    resetUploadProgress();
    const routes = { detail: server(), list: listing([]) };
    routeGet(routes);
    const requests = holdRequests();
    renderPage();
    await openFiles();
    await screen.findByText(t("files.empty"));
    fireEvent.drop(document.querySelector(".file-tree") as HTMLElement, {
      dataTransfer: dataTransfer([
        new File(["hello"], "a.txt"),
        new File(["hi"], "b.txt"),
      ]),
    });

    await waitFor(() => expect(requests).toHaveLength(1));
    routes.list = listing([{ name: "a.txt", kind: "file" }]);
    await act(async () => requests[0].done());
    await waitFor(() => expect(requests).toHaveLength(2));
    act(() => requests[1].send(100, 202));
    fireEvent.click(screen.getByRole("button", { name: t("common.cancel") }));

    expect(await screen.findByText(/a\.txt/)).toBeInTheDocument();
  });

  // The list shows a stored file before any read of the folder holds it. The
  // read that does must not take the row away and draw it again: the page would
  // flash, and a focused row lose its focus.
  it("keeps a stored file's row while the read that lists it lands (#5789)", async () => {
    resetUploadProgress();
    const routes = { detail: server(), list: listing([]) };
    routeGet(routes);
    const requests = holdRequests();
    renderPage();
    await openFiles();
    await screen.findByText(t("files.empty"));
    fireEvent.drop(document.querySelector(".file-tree") as HTMLElement, {
      dataTransfer: dataTransfer([
        new File(["hello"], "a.txt"),
        new File(["hi"], "b.txt"),
      ]),
    });
    await waitFor(() => expect(requests).toHaveLength(1));
    await act(async () => requests[0].done());
    const row = await screen.findByText(/a\.txt/);
    await waitFor(() => expect(requests).toHaveLength(2));

    // c.txt is in the read only, so its row says that the read has landed.
    routes.list = listing([
      { name: "a.txt", kind: "file" },
      { name: "c.txt", kind: "file" },
    ]);
    fireEvent.click(screen.getByRole("button", { name: t("common.cancel") }));
    await screen.findByText(/c\.txt/);

    expect(row).toBeInTheDocument();
  });

  // Once a file's body is sent the API stores it anyway, so Cancel leaves that
  // request to its answer and stops only the files not yet sent; the list then
  // shows the file too.
  it("lists the file whose body was sent when a drop is cancelled (#5022)", async () => {
    resetUploadProgress();
    const routes = { detail: server(), list: listing([]) };
    routeGet(routes);
    const requests = holdRequests();
    renderPage();
    await openFiles();
    await screen.findByText(t("files.empty"));
    fireEvent.drop(document.querySelector(".file-tree") as HTMLElement, {
      dataTransfer: dataTransfer([
        new File(["hello"], "a.txt"),
        new File(["hi"], "b.txt"),
        new File(["hey"], "c.txt"),
      ]),
    });

    await waitFor(() => expect(requests).toHaveLength(1));
    routes.list = listing([{ name: "a.txt", kind: "file" }]);
    await act(async () => requests[0].done());
    await waitFor(() => expect(requests).toHaveLength(2));
    act(() => requests[1].send(202, 202));
    fireEvent.click(screen.getByRole("button", { name: t("common.cancel") }));
    await act(async () => {});
    // The API stores b.txt only once it answers.
    routes.list = listing([
      { name: "a.txt", kind: "file" },
      { name: "b.txt", kind: "file" },
    ]);
    await act(async () => requests[1].done());

    expect(await screen.findByText(/b\.txt/)).toBeInTheDocument();
    expect(screen.getByText(/a\.txt/)).toBeInTheDocument();
    expect(mockPostFormWithProgress).toHaveBeenCalledTimes(2);
  });

  // An archive replaces files in the folder, so the viewer reads again when its
  // extract is answered, whatever becomes of another upload.
  it("cancels the upload its Cancel is shown for, beside an extract whose body is sent (#5625)", async () => {
    const routes = {
      detail: server(),
      list: listing([
        { name: "a.txt", kind: "file" },
        { name: "world.zip", kind: "file" },
      ]),
      content: { path: "a.txt", content_base64: btoa("old") },
    };
    routeGet(routes);
    const requests = holdRequests();
    renderPage();
    await openFiles();
    fireEvent.click(await screen.findByText(/a\.txt/));
    await screen.findByDisplayValue("old");
    fireEvent.drop(document.querySelector(".file-tree") as HTMLElement, {
      dataTransfer: dataTransfer([new File(["hello"], "large.bin")]),
    });
    await waitFor(() => expect(requests).toHaveLength(1));
    act(() => requests[0].send(100, 1000));
    fireEvent.contextMenu(screen.getByText(/world\.zip/));
    fireEvent.click(
      screen.getByRole("menuitem", {
        name: t("files.contextMenu.extractHere"),
      }),
    );
    await waitFor(() => expect(requests).toHaveLength(2));
    act(() => requests[1].send(300, 300));

    expect(
      screen
        .getAllByRole("progressbar")
        .map((bar) => bar.getAttribute("aria-valuenow")),
    ).toEqual(["10", "100"]);
    const cancel = screen.getByRole("button", { name: t("common.cancel") });
    expect(cancel).toHaveAccessibleDescription("large.bin");
    fireEvent.click(cancel);
    expect(requests.map(({ signal }) => signal.aborted)).toEqual([true, false]);
    expect(screen.getAllByRole("progressbar")).toHaveLength(1);

    routes.content = { path: "a.txt", content_base64: btoa("extracted") };
    await act(async () => requests[1].done());
    expect(await screen.findByDisplayValue("extracted")).toBeInTheDocument();
    expect(screen.queryByRole("progressbar")).toBeNull();
  });

  // The files before the refused one are stored, so the list shows them, beside
  // the refusal's toast.
  it("lists the files a drop stored before a refused one (#5021)", async () => {
    resetUploadProgress();
    const routes = { detail: server(), list: listing([]) };
    routeGet(routes);
    mockPostFormWithProgress
      .mockResolvedValueOnce(undefined)
      .mockRejectedValueOnce(
        new ApiError(422, {
          reason: "platform_managed_key",
          key: "server-port",
        }),
      );
    renderPage();
    await openFiles();
    await screen.findByText(t("files.empty"));
    routes.list = listing([{ name: "a.txt", kind: "file" }]);
    fireEvent.drop(document.querySelector(".file-tree") as HTMLElement, {
      dataTransfer: dataTransfer([
        new File(["hello"], "a.txt"),
        new File(["server-port=1\n"], "server.properties"),
      ]),
    });

    expect(
      await screen.findByText(
        t("files.error.platformManagedKey", { key: "server-port" }),
      ),
    ).toBeInTheDocument();
    expect(await screen.findByText(/a\.txt/)).toBeInTheDocument();
  });
});

describe("ServerFilesTab multi-select", () => {
  it("shows checkboxes on each file row when canEdit is true", async () => {
    routeGet({
      detail: server(),
      list: listing([
        { name: "a.txt", kind: "file" },
        { name: "b.txt", kind: "file" },
      ]),
    });
    renderPage();
    await openFiles();
    await screen.findByText(/a\.txt/);

    expect(screen.getByRole("checkbox", { name: "a.txt" })).toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: "b.txt" })).toBeInTheDocument();
  });

  it("hides checkboxes when canEdit is false", async () => {
    mockCan = (code) => code !== "file:edit";
    routeGet({
      detail: server(),
      list: listing([{ name: "a.txt", kind: "file" }]),
    });
    renderPage();
    await openFiles();
    await screen.findByText(/a\.txt/);

    expect(
      screen.queryByRole("checkbox", { name: "a.txt" }),
    ).not.toBeInTheDocument();
  });

  it("toggles individual selection on checkbox click", async () => {
    routeGet({
      detail: server(),
      list: listing([
        { name: "a.txt", kind: "file" },
        { name: "b.txt", kind: "file" },
      ]),
    });
    renderPage();
    await openFiles();
    await screen.findByText(/a\.txt/);

    const checkA = screen.getByRole("checkbox", { name: "a.txt" });
    fireEvent.click(checkA);
    expect(checkA).toBeChecked();
    expect(
      screen.getByText(t("files.selectedCount", { count: 1 })),
    ).toBeInTheDocument();

    fireEvent.click(checkA);
    expect(checkA).not.toBeChecked();
  });

  it("selects a range with shift-click", async () => {
    routeGet({
      detail: server(),
      list: listing([
        { name: "a.txt", kind: "file" },
        { name: "b.txt", kind: "file" },
        { name: "c.txt", kind: "file" },
        { name: "d.txt", kind: "file" },
      ]),
    });
    renderPage();
    await openFiles();
    await screen.findByText(/a\.txt/);

    fireEvent.click(screen.getByRole("checkbox", { name: "a.txt" }));
    // Shift-click selects the range a, b, c.
    fireEvent.click(screen.getByRole("checkbox", { name: "c.txt" }), {
      shiftKey: true,
    });

    expect(screen.getByRole("checkbox", { name: "a.txt" })).toBeChecked();
    expect(screen.getByRole("checkbox", { name: "b.txt" })).toBeChecked();
    expect(screen.getByRole("checkbox", { name: "c.txt" })).toBeChecked();
    expect(screen.getByRole("checkbox", { name: "d.txt" })).not.toBeChecked();
    expect(
      screen.getByText(t("files.selectedCount", { count: 3 })),
    ).toBeInTheDocument();
  });

  it("toggles individual items with ctrl-click", async () => {
    routeGet({
      detail: server(),
      list: listing([
        { name: "a.txt", kind: "file" },
        { name: "b.txt", kind: "file" },
      ]),
    });
    renderPage();
    await openFiles();
    await screen.findByText(/a\.txt/);

    fireEvent.click(screen.getByRole("checkbox", { name: "a.txt" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "b.txt" }), {
      ctrlKey: true,
    });

    expect(screen.getByRole("checkbox", { name: "a.txt" })).toBeChecked();
    expect(screen.getByRole("checkbox", { name: "b.txt" })).toBeChecked();

    fireEvent.click(screen.getByRole("checkbox", { name: "b.txt" }), {
      ctrlKey: true,
    });
    expect(screen.getByRole("checkbox", { name: "b.txt" })).not.toBeChecked();
  });

  it("shows Select all button and selects all entries", async () => {
    routeGet({
      detail: server(),
      list: listing([
        { name: "a.txt", kind: "file" },
        { name: "b.txt", kind: "file" },
      ]),
    });
    renderPage();
    await openFiles();
    await screen.findByText(/a\.txt/);

    const selectAllBtn = screen.getByRole("button", {
      name: t("files.selectAll"),
    });
    fireEvent.click(selectAllBtn);

    expect(screen.getByRole("checkbox", { name: "a.txt" })).toBeChecked();
    expect(screen.getByRole("checkbox", { name: "b.txt" })).toBeChecked();
    expect(
      screen.getByText(t("files.selectedCount", { count: 2 })),
    ).toBeInTheDocument();

    const deselectBtn = screen.getByRole("button", {
      name: t("files.deselectAll"),
    });
    fireEvent.click(deselectBtn);

    expect(screen.getByRole("checkbox", { name: "a.txt" })).not.toBeChecked();
    expect(screen.getByRole("checkbox", { name: "b.txt" })).not.toBeChecked();
  });

  it("clears selection on directory change", async () => {
    mockApi.get.mockImplementation((path: string) => {
      if (path.includes("path=world")) {
        return Promise.resolve(listing([{ name: "level.dat", kind: "file" }]));
      }
      if (path.includes("/files?path=")) {
        return Promise.resolve(
          listing([
            { name: "world", kind: "directory" },
            { name: "a.txt", kind: "file" },
          ]),
        );
      }
      return Promise.resolve(server());
    });
    renderPage();
    await openFiles();
    await screen.findByText(/a\.txt/);

    fireEvent.click(screen.getByRole("checkbox", { name: "a.txt" }));
    expect(screen.getByRole("checkbox", { name: "a.txt" })).toBeChecked();

    fireEvent.click(screen.getByText(/world/));
    await screen.findByText(/level\.dat/);

    expect(
      screen.queryByText(t("files.selectedCount", { count: 1 })),
    ).not.toBeInTheDocument();
  });

  // With a.txt, b.txt and c.txt checked, a.txt goes, and leaves the
  // selection. The Delete key's delete of b.txt fails after a.txt's: b.txt
  // stays checked, unless its failure may have landed, and so does c.txt,
  // which the Delete key never sent.
  const rowMenuOfA = (item: keyof typeof en) => {
    fireEvent.contextMenu(
      screen
        .getByRole("checkbox", { name: "a.txt" })
        .closest("li") as HTMLElement,
      { clientX: 100, clientY: 200 },
    );
    fireEvent.click(screen.getByRole("menuitem", { name: t(item) }));
  };
  const click = (name: keyof typeof en) =>
    fireEvent.click(
      screen.getAllByRole("button", { name: t(name) }).at(-1) as HTMLElement,
    );
  const deleteKey = () => {
    fireEvent.keyDown(document, { key: "Delete" });
    click("files.delete.confirm");
  };
  const failed = new ApiError(500, {});
  const mayHaveLanded = new ApiError(503, { reason: "storage_unavailable" });
  it.each<[string, () => unknown, ApiError, string[]]>([
    [
      "a row delete",
      () => {
        rowMenuOfA("files.contextMenu.delete");
        click("files.delete.confirm");
      },
      failed,
      ["b.txt", "c.txt"],
    ],
    [
      "the viewer's Delete",
      async () => {
        fireEvent.click(screen.getByText(/a\.txt/));
        const viewer = within(
          (await screen.findByLabelText(t("files.editorLabel"))).closest(
            ".file-viewer",
          ) as HTMLElement,
        );
        fireEvent.click(
          viewer.getByRole("button", { name: t("files.delete") }),
        );
        click("files.delete.confirm");
      },
      failed,
      ["b.txt", "c.txt"],
    ],
    [
      "a rename",
      () => {
        rowMenuOfA("files.contextMenu.rename");
        fireEvent.change(screen.getByLabelText(t("files.newName")), {
          target: { value: "z.txt" },
        });
        click("files.rename");
      },
      failed,
      ["b.txt", "c.txt"],
    ],
    ["the Delete key", deleteKey, failed, ["b.txt", "c.txt"]],
    [
      "the Delete key, b.txt's delete maybe landing,",
      deleteKey,
      mayHaveLanded,
      ["c.txt"],
    ],
  ])(
    "drops a path from the selection when %s takes it",
    async (_name, take, bError, checked) => {
      mockApi.get.mockImplementation((url: string) => {
        if (!url.includes("/files?path=")) return Promise.resolve(server());
        if (!url.includes("list=")) {
          return Promise.resolve({
            path: "a.txt",
            content_base64: encodeUtf8Base64("text"),
          });
        }
        return Promise.resolve(
          listing([
            { name: "a.txt", kind: "file" },
            { name: "b.txt", kind: "file" },
            { name: "c.txt", kind: "file" },
          ]),
        );
      });
      mockApi.delete.mockImplementation((url: string) =>
        url.endsWith("b.txt")
          ? Promise.reject(bError)
          : Promise.resolve(undefined),
      );
      mockApi.post.mockResolvedValue(undefined);
      renderPage();
      await openFiles();
      for (const name of ["a.txt", "b.txt", "c.txt"]) {
        fireEvent.click(await screen.findByRole("checkbox", { name }));
      }
      await take();

      await waitFor(() =>
        expect(
          document.querySelector(".files-selected-count")?.textContent,
        ).toBe(t("files.selectedCount", { count: checked.length })),
      );
      for (const name of ["a.txt", "b.txt", "c.txt"]) {
        expect(
          (screen.getByRole("checkbox", { name }) as HTMLInputElement).checked,
          name,
        ).toBe(checked.includes(name));
      }
    },
  );

  it("keeps a path in the selection when a rename leaves its name as it was", async () => {
    mockApi.get.mockImplementation((url: string) =>
      Promise.resolve(
        url.includes("/files?path=")
          ? listing([
              { name: "a.txt", kind: "file" },
              { name: "b.txt", kind: "file" },
            ])
          : server(),
      ),
    );
    mockApi.post.mockResolvedValue(undefined);
    renderPage();
    await openFiles();
    fireEvent.click(await screen.findByRole("checkbox", { name: "a.txt" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "b.txt" }));
    rowMenuOfA("files.contextMenu.rename");
    click("files.rename");

    await waitFor(() =>
      expect(mockApi.post).toHaveBeenCalledWith(
        expect.stringContaining("/files/rename"),
        { body: JSON.stringify({ from: "a.txt", to: "a.txt" }) },
      ),
    );
    await screen.findByText(t("files.renamed"));
    expect(document.querySelector(".files-selected-count")?.textContent).toBe(
      t("files.selectedCount", { count: 2 }),
    );
    expect(screen.getByRole("checkbox", { name: "a.txt" })).toBeChecked();
  });
});

describe("ServerFilesTab bulk operations", () => {
  it("shows bulk action buttons only when items are selected", async () => {
    routeGet({
      detail: server(),
      list: listing([
        { name: "a.txt", kind: "file" },
        { name: "b.txt", kind: "file" },
      ]),
    });
    renderPage();
    await openFiles();
    await screen.findByText(/a\.txt/);

    expect(
      screen.queryByRole("button", { name: t("files.bulk.delete") }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: t("files.bulk.download") }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: t("files.bulk.move") }),
    ).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("checkbox", { name: "a.txt" }));

    expect(
      screen.getByRole("button", { name: t("files.bulk.delete") }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: t("files.bulk.download") }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: t("files.bulk.move") }),
    ).toBeInTheDocument();
  });

  it("bulk deletes selected items after confirmation", async () => {
    routeGet({
      detail: server(),
      list: listing([
        { name: "a.txt", kind: "file" },
        { name: "b.txt", kind: "file" },
      ]),
    });
    mockApi.delete.mockResolvedValue(undefined);
    renderPage();
    await openFiles();
    await screen.findByText(/a\.txt/);

    fireEvent.click(screen.getByRole("checkbox", { name: "a.txt" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "b.txt" }), {
      ctrlKey: true,
    });

    fireEvent.click(
      screen.getByRole("button", { name: t("files.bulk.delete") }),
    );
    expect(
      screen.getByText(t("files.bulk.delete.dialogBody", { count: 2 })),
    ).toBeInTheDocument();

    fireEvent.click(
      screen.getByRole("button", { name: t("files.bulk.delete.confirm") }),
    );

    await waitFor(() => expect(mockApi.delete).toHaveBeenCalledTimes(2));
    expect(mockApi.delete).toHaveBeenCalledWith(`${FILES_BASE}?path=a.txt`);
    expect(mockApi.delete).toHaveBeenCalledWith(`${FILES_BASE}?path=b.txt`);
  });

  it("saves no bulk download, and says nothing, once the session has ended (#5586)", async () => {
    routeGet({
      detail: server(),
      list: listing([
        { name: "a.txt", kind: "file" },
        { name: "b.txt", kind: "file" },
      ]),
    });
    mockDownload.fetchFileBlob.mockResolvedValue(new Blob(["A"]));
    let finish: () => void = () => {};
    vi.mocked(zip).mockImplementationOnce(((
      _files: AsyncZippable,
      done: (error: null, data: Uint8Array<ArrayBuffer>) => void,
    ) => {
      finish = () => done(null, new Uint8Array(1));
    }) as typeof zip);
    const createObjectURL = vi.spyOn(URL, "createObjectURL");
    renderPage();
    await openFiles();
    fireEvent.click(await screen.findByRole("checkbox", { name: "a.txt" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "b.txt" }), {
      ctrlKey: true,
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("files.bulk.download") }),
    );
    await waitFor(() => expect(zip).toHaveBeenCalled());

    act(() => hardLogout());
    signIn("bob");
    finish();
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));

    expect(createObjectURL).not.toHaveBeenCalled();
    expect(document.querySelector(".toast")).toBeNull();
  });

  it("cancels a paste still being sent when the session ends (#5625)", async () => {
    routeGet({
      detail: server(),
      list: listing([{ name: "a.txt", kind: "file" }]),
    });
    mockDownload.fetchFileBlob.mockResolvedValue(new Blob(["A"]));
    mockPostFormWithProgress.mockReturnValue(new Promise(() => {}));
    renderPage();
    await openFiles();
    fireEvent.click(await screen.findByRole("checkbox", { name: "a.txt" }));
    fireEvent.keyDown(document, { key: "c", ctrlKey: true });
    fireEvent.keyDown(document, { key: "v", ctrlKey: true });
    fireEvent.click(
      await screen.findByRole("button", {
        name: t("files.overwrite.overwrite"),
      }),
    );
    await waitFor(() => expect(mockPostFormWithProgress).toHaveBeenCalled());

    act(() => hardLogout());

    const signal = mockPostFormWithProgress.mock.calls[0][3] as AbortSignal;
    expect(signal?.aborted).toBe(true);
  });

  it("uploads no dropped folder still being read when the session ended (#5586)", async () => {
    routeGet({ detail: server(), list: listing([]) });
    renderPage();
    await openFiles();
    await screen.findByText(t("files.empty"));
    const reads: Array<(entries: unknown[]) => void> = [];
    const folder = new MockDataTransfer();
    folder.addFile(new File([], ""), {
      isFile: false,
      isDirectory: true,
      name: "my-folder",
      createReader: () => ({ readEntries: (cb) => reads.push(cb) }),
    });
    fireEvent.drop(document.querySelector(".file-tree") as HTMLElement, {
      dataTransfer: folder,
    });
    await waitFor(() => expect(reads).toHaveLength(1));

    act(() => hardLogout());
    signIn("bob");
    reads[0]([
      {
        isFile: true,
        isDirectory: false,
        name: "readme.txt",
        file: (resolve: (f: File) => void) =>
          resolve(new File(["hello"], "readme.txt")),
      },
    ]);
    reads[1]([]);
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));

    expect(mockApi.post).not.toHaveBeenCalled();
    expect(mockPostFormWithProgress).not.toHaveBeenCalled();
  });

  it("bulk downloads selected files as a single ZIP", async () => {
    routeGet({
      detail: server(),
      list: listing([
        { name: "a.txt", kind: "file" },
        { name: "b.txt", kind: "file" },
      ]),
    });
    mockDownload.fetchFileBlob.mockImplementation((path: string) =>
      Promise.resolve(new Blob([path.endsWith("a.txt") ? "A" : "B"])),
    );
    const createObjectURL = vi.spyOn(URL, "createObjectURL");
    const revokeObjectURL = vi.spyOn(URL, "revokeObjectURL");
    renderPage();
    await openFiles();
    await screen.findByText(/a\.txt/);

    fireEvent.click(screen.getByRole("checkbox", { name: "a.txt" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "b.txt" }), {
      ctrlKey: true,
    });

    fireEvent.click(
      screen.getByRole("button", { name: t("files.bulk.download") }),
    );

    await screen.findByText(t("files.bulk.download.done", { done: 2 }));
    // Several files go through fetchFileBlob into one ZIP.
    await waitFor(() =>
      expect(mockDownload.fetchFileBlob).toHaveBeenCalledTimes(2),
    );
    expect(mockDownload.fetchFileBlob).toHaveBeenCalledWith(
      `${FILES_BASE}/download?path=a.txt`,
      expect.any(AbortSignal),
      expect.any(Number),
    );
    expect(mockDownload.fetchFileBlob).toHaveBeenCalledWith(
      `${FILES_BASE}/download?path=b.txt`,
      expect.any(AbortSignal),
      expect.any(Number),
    );
    expect(mockDownload.downloadFile).not.toHaveBeenCalled();
    expect(createObjectURL).toHaveBeenCalledTimes(1);
    const blob = createObjectURL.mock.calls[0][0] as Blob;
    expect(blob.type).toBe("application/zip");
    const archive = unzipSync(new Uint8Array(await blob.arrayBuffer()));
    expect(Object.keys(archive).sort()).toEqual(["a.txt", "b.txt"]);
    expect(new TextDecoder().decode(archive["a.txt"])).toBe("A");
    expect(new TextDecoder().decode(archive["b.txt"])).toBe("B");
    await waitFor(() =>
      expect(revokeObjectURL).toHaveBeenCalledWith("blob:fake"),
    );
    createObjectURL.mockRestore();
    revokeObjectURL.mockRestore();
  });

  it("stops reading the item that passes the aggregate cap mid-stream (#2063, #3757)", async () => {
    routeGet({
      detail: server(),
      list: listing([
        { name: "a.bin", kind: "file", size: 8 },
        { name: "world", kind: "directory" },
        { name: "world_nether", kind: "directory" },
      ]),
    });
    // The real reader, so the bytes it pulls are the ones counted.
    const { fetchFileBlob } =
      await vi.importActual<typeof import("../api/download.ts")>(
        "../api/download.ts",
      );
    mockDownload.fetchFileBlob.mockImplementation(fetchFileBlob);
    // Every item streams 8 one-byte chunks with no Content-Length, the shape
    // a directory ZIP arrives in. The pre-check prices the directories at 0,
    // so with a 10-byte cap only the running total can catch the second item
    // (8 + 8 > 10).
    const ITEM_BYTES = 8;
    const streams: Record<string, { read: number; finished: boolean }> = {};
    const fetchSpy = vi
      .spyOn(globalThis, "fetch")
      .mockImplementation((input) => {
        const name =
          new URLSearchParams(String(input).split("?")[1]).get("path") ?? "";
        const state = { read: 0, finished: false };
        streams[name] = state;
        const body = new ReadableStream<Uint8Array>(
          {
            pull(controller) {
              if (state.read === ITEM_BYTES) {
                state.finished = true;
                controller.close();
                return;
              }
              state.read += 1;
              controller.enqueue(new Uint8Array([0x41]));
            },
            cancel() {
              state.finished = true;
            },
          },
          { highWaterMark: 0 },
        );
        return Promise.resolve(new Response(body, { status: 200 }));
      });
    const createObjectURL = vi.spyOn(URL, "createObjectURL");
    renderFilesTab({ maxBulkDownloadBytes: 10 });
    await screen.findByText(/world_nether/);

    fireEvent.click(screen.getByRole("checkbox", { name: "a.bin" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "world" }), {
      ctrlKey: true,
    });
    fireEvent.click(screen.getByRole("checkbox", { name: "world_nether" }), {
      ctrlKey: true,
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("files.bulk.download") }),
    );

    // The first item is read whole; the second is cancelled once it passes
    // the 2 bytes that remain, before its end.
    await waitFor(() => expect(streams.world?.finished).toBe(true));
    expect(streams["a.bin"].read).toBe(ITEM_BYTES);
    expect(streams.world.read).toBeLessThan(ITEM_BYTES);
    await screen.findByText(t("files.bulk.download.stopped"));
    // The third item is never fetched, and no partial ZIP is saved.
    expect(fetchSpy).toHaveBeenCalledTimes(2);
    expect(createObjectURL).not.toHaveBeenCalled();
  });

  it("says a folder in a multi-item selection cannot be sized in advance (#3757)", async () => {
    routeGet({
      detail: server(),
      list: listing([
        { name: "world", kind: "directory" },
        { name: "a.txt", kind: "file", size: 4 },
      ]),
    });
    renderPage();
    await openFiles();
    await screen.findByText(/a\.txt/);
    const note = t("files.bulk.download.folderNote");

    // A lone folder streams through a download grant with no cap.
    fireEvent.click(screen.getByRole("checkbox", { name: "world" }));
    expect(screen.queryByText(note)).not.toBeInTheDocument();

    // With another item it joins the capped ZIP, which cannot price it.
    fireEvent.click(screen.getByRole("checkbox", { name: "a.txt" }), {
      ctrlKey: true,
    });
    expect(screen.getByText(note)).toBeInTheDocument();
    expect(en["files.bulk.download.folderNote"]).toBe(
      "A folder's size is not known in advance: the download stops if the total passes the 512 MiB limit.",
    );
    expect(ja["files.bulk.download.folderNote"]).toBe(
      "フォルダのサイズは事前にわかりません。合計が 512 MiB の上限を超えた時点でダウンロードを中止します。",
    );
  });

  it("aborts the bulk ZIP download when the tab unmounts mid-fetch (#1728)", async () => {
    routeGet({
      detail: server(),
      list: listing([
        { name: "a.txt", kind: "file" },
        { name: "b.txt", kind: "file" },
      ]),
    });
    // Emulate fetch's abort contract: stay pending until the signal fires.
    mockDownload.fetchFileBlob.mockImplementation(
      (_path: string, signal?: AbortSignal) =>
        new Promise<Blob>((_, reject) => {
          signal?.addEventListener("abort", () =>
            reject(new DOMException("aborted", "AbortError")),
          );
        }),
    );
    const { unmount } = renderPage();
    await openFiles();
    await screen.findByText(/a\.txt/);

    fireEvent.click(screen.getByRole("checkbox", { name: "a.txt" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "b.txt" }), {
      ctrlKey: true,
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("files.bulk.download") }),
    );

    await waitFor(() =>
      expect(mockDownload.fetchFileBlob).toHaveBeenCalledTimes(1),
    );
    const signal = mockDownload.fetchFileBlob.mock.calls[0][1] as AbortSignal;
    expect(signal.aborted).toBe(false);

    unmount();

    expect(signal.aborted).toBe(true);
    // The aborted loop fetches no further file.
    await act(async () => {
      await Promise.resolve();
    });
    expect(mockDownload.fetchFileBlob).toHaveBeenCalledTimes(1);
  });

  it("bulk downloads a single file directly without ZIP", async () => {
    routeGet({
      detail: server(),
      list: listing([
        { name: "a.txt", kind: "file" },
        { name: "b.txt", kind: "file" },
      ]),
    });
    renderPage();
    await openFiles();
    await screen.findByText(/a\.txt/);

    fireEvent.click(screen.getByRole("checkbox", { name: "a.txt" }));

    fireEvent.click(
      screen.getByRole("button", { name: t("files.bulk.download") }),
    );

    await waitFor(() =>
      expect(mockDownload.downloadFile).toHaveBeenCalledTimes(1),
    );
    expect(mockDownload.downloadFile).toHaveBeenCalledWith(
      `${FILES_BASE}/download?path=a.txt`,
      "a.txt",
      expect.any(AbortSignal),
    );
    expect(mockDownload.fetchFileBlob).not.toHaveBeenCalled();
  });

  it("names a bulk-selected directory's nested ZIP entry with .zip (#2018)", async () => {
    routeGet({
      detail: server(),
      list: listing([
        { name: "world", kind: "directory" },
        { name: "a.txt", kind: "file" },
      ]),
    });
    const blobs: Blob[] = [];
    const createObjectURL = vi
      .spyOn(URL, "createObjectURL")
      .mockImplementation((obj: Blob | MediaSource) => {
        blobs.push(obj as Blob);
        return "blob:fake";
      });
    renderPage();
    await openFiles();
    await screen.findByText(/world/);

    fireEvent.click(screen.getByRole("checkbox", { name: "world" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "a.txt" }), {
      ctrlKey: true,
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("files.bulk.download") }),
    );

    await waitFor(() => expect(createObjectURL).toHaveBeenCalled());
    const names = Object.keys(
      unzipSync(new Uint8Array(await blobs[0].arrayBuffer())),
    );
    // The directory's bytes are themselves a ZIP.
    expect(names).toContain("world.zip");
    expect(names).toContain("a.txt");
    createObjectURL.mockRestore();
  });

  it("keeps a directory and its sibling .zip file as distinct ZIP entries (#2018)", async () => {
    routeGet({
      detail: server(),
      list: listing([
        { name: "world", kind: "directory" },
        { name: "world.zip", kind: "file", size: 10 },
      ]),
    });
    // Distinct bytes per path so an overwrite is visible, not just a key clash.
    mockDownload.fetchFileBlob.mockImplementation((path: string) =>
      Promise.resolve(new Blob([path.endsWith("world") ? "DIR" : "FILE"])),
    );
    const blobs: Blob[] = [];
    const createObjectURL = vi
      .spyOn(URL, "createObjectURL")
      .mockImplementation((obj: Blob | MediaSource) => {
        blobs.push(obj as Blob);
        return "blob:fake";
      });
    renderPage();
    await openFiles();
    await screen.findByRole("checkbox", { name: "world.zip" });

    // Select the directory first: suffixing `world` -> `world.zip` would claim
    // the sibling file's own name and silently drop one of the two.
    fireEvent.click(screen.getByRole("checkbox", { name: "world" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "world.zip" }), {
      ctrlKey: true,
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("files.bulk.download") }),
    );

    await waitFor(() => expect(createObjectURL).toHaveBeenCalled());
    const archive = unzipSync(new Uint8Array(await blobs[0].arrayBuffer()));
    expect(Object.keys(archive)).toHaveLength(2);
    const decode = (name: string) => new TextDecoder().decode(archive[name]);
    expect(decode("world.zip")).toBe("FILE");
    expect(decode("world")).toBe("DIR");
    createObjectURL.mockRestore();
  });

  it("bulk moves selected items to a destination directory", async () => {
    routeGet({
      detail: server(),
      list: listing([
        { name: "a.txt", kind: "file" },
        { name: "b.txt", kind: "file" },
      ]),
    });
    mockApi.post.mockResolvedValue(undefined);
    renderPage();
    await openFiles();
    await screen.findByText(/a\.txt/);

    fireEvent.click(screen.getByRole("checkbox", { name: "a.txt" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "b.txt" }), {
      ctrlKey: true,
    });

    fireEvent.click(screen.getByRole("button", { name: t("files.bulk.move") }));

    const input = screen.getByLabelText(t("files.bulk.move.destLabel"));
    fireEvent.change(input, { target: { value: "archive" } });
    fireEvent.click(
      screen.getByRole("button", { name: t("files.bulk.move.confirm") }),
    );

    await waitFor(() => expect(mockApi.post).toHaveBeenCalledTimes(2));
    const calls = mockApi.post.mock.calls;
    expect(calls[0][0]).toBe(`${FILES_BASE}/rename`);
    expect(JSON.parse(calls[0][1].body)).toEqual({
      from: "a.txt",
      to: "archive/a.txt",
    });
    expect(calls[1][0]).toBe(`${FILES_BASE}/rename`);
    expect(JSON.parse(calls[1][1].body)).toEqual({
      from: "b.txt",
      to: "archive/b.txt",
    });
  });

  // The download API is at-rest only too. Each control names the stop with the
  // same neutral reason, not the upload and folder one.
  it.each([
    ["delete", "files.bulk.delete"],
    ["download", "files.bulk.download"],
    ["move", "files.bulk.move"],
  ] as const)(
    "disables bulk %s with the stop reason when server is running",
    async (_label, name) => {
      routeGet({
        detail: server({ observed_state: "running", desired_state: "running" }),
        list: listing([
          { name: "a.txt", kind: "file" },
          { name: "b.txt", kind: "file" },
        ]),
      });
      renderPage();
      await openFiles();
      await screen.findByText(/a\.txt/);

      fireEvent.click(screen.getByRole("checkbox", { name: "a.txt" }));

      const button = screen.getByRole("button", { name: t(name) });
      expect(button).toBeDisabled();
      expect(button).toHaveAttribute("title", t("files.error.notStopped"));
    },
  );

  it("reports partial failure on bulk delete", async () => {
    routeGet({
      detail: server(),
      list: listing([
        { name: "a.txt", kind: "file" },
        { name: "b.txt", kind: "file" },
      ]),
    });
    mockApi.delete.mockImplementation((path: string) => {
      if (path.includes("a.txt")) return Promise.resolve(undefined);
      return Promise.reject(new ApiError(500, undefined));
    });
    renderPage();
    await openFiles();
    await screen.findByText(/a\.txt/);

    fireEvent.click(screen.getByRole("checkbox", { name: "a.txt" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "b.txt" }), {
      ctrlKey: true,
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("files.bulk.delete") }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("files.bulk.delete.confirm") }),
    );

    await waitFor(() =>
      expect(
        screen.getByText(
          t("files.bulk.delete.partial", { done: 1, total: 2, failed: 1 }),
        ),
      ).toBeInTheDocument(),
    );
  });

  // A bulk action that fails for some items keeps its count, and the first item
  // that failed shows the toast its single-item action shows.
  const selectBoth = async (first: string, second: string) => {
    renderPage();
    await openFiles();
    fireEvent.click(await screen.findByRole("checkbox", { name: first }));
    fireEvent.click(screen.getByRole("checkbox", { name: second }), {
      ctrlKey: true,
    });
  };

  it.each(["en", "ja"] as const)(
    "names the item whose name a bulk move finds taken (%s)",
    async (language) => {
      routeGet({
        detail: server(),
        list: listing([
          { name: "a.txt", kind: "file" },
          { name: "b.txt", kind: "file" },
        ]),
      });
      mockApi.post.mockImplementation((_url: string, init: { body: string }) =>
        JSON.parse(init.body).from === "a.txt"
          ? Promise.reject(new ApiError(409, { reason: "destination_exists" }))
          : Promise.resolve(undefined),
      );
      setLanguage(language);
      try {
        await selectBoth("a.txt", "b.txt");
        fireEvent.click(
          screen.getByRole("button", { name: t("files.bulk.move") }),
        );
        fireEvent.change(
          screen.getByLabelText(t("files.bulk.move.destLabel")),
          { target: { value: "archive" } },
        );
        fireEvent.click(
          screen.getByRole("button", { name: t("files.bulk.move.confirm") }),
        );

        expect(
          await screen.findByText(
            t("files.error.moveConflict", { name: "a.txt" }),
          ),
        ).toBeInTheDocument();
        expect(
          screen.getByText(
            t("files.bulk.move.partial", { done: 1, total: 2, failed: 1 }),
          ),
        ).toBeInTheDocument();
      } finally {
        act(() => {
          setLanguage("en");
        });
      }
    },
  );

  it.each([
    [
      "the Delete key",
      () => {
        fireEvent.keyDown(document, { key: "Delete" });
        fireEvent.click(
          screen
            .getAllByRole("button", { name: t("files.delete.confirm") })
            .at(-1) as HTMLElement,
        );
      },
    ],
    [
      "a bulk delete",
      () => {
        fireEvent.click(
          screen.getByRole("button", { name: t("files.bulk.delete") }),
        );
        fireEvent.click(
          screen.getByRole("button", { name: t("files.bulk.delete.confirm") }),
        );
      },
    ],
  ])("words a platform-managed key the same for %s", async (_door, remove) => {
    routeGet({
      detail: server(),
      list: listing([
        { name: "a.txt", kind: "file" },
        { name: "server.properties", kind: "file" },
      ]),
    });
    mockApi.delete.mockImplementation((url: string) =>
      url.endsWith("server.properties")
        ? Promise.reject(
            new ApiError(422, {
              reason: "platform_managed_key",
              key: "server-port",
            }),
          )
        : Promise.resolve(undefined),
    );
    await selectBoth("server.properties", "a.txt");
    remove();

    expect(
      await screen.findByText(
        t("files.error.platformManagedKey", { key: "server-port" }),
      ),
    ).toBeInTheDocument();
  });

  it.each([
    ["one item", ["b.txt"]],
    ["two items", ["a.txt", "b.txt"]],
  ])(
    "shows why a bulk download of %s failed on an item",
    async (_case, names) => {
      routeGet({
        detail: server(),
        list: listing([
          { name: "a.txt", kind: "file" },
          { name: "b.txt", kind: "file" },
        ]),
      });
      const gone = () =>
        Promise.reject(new ApiError(404, { reason: "not_found" }));
      mockDownload.downloadFile.mockImplementation(gone);
      mockDownload.fetchFileBlob.mockImplementation((path: string) =>
        path.endsWith("b.txt") ? gone() : Promise.resolve(new Blob(["A"])),
      );
      renderPage();
      await openFiles();
      for (const name of names) {
        fireEvent.click(await screen.findByRole("checkbox", { name }), {
          ctrlKey: true,
        });
      }
      fireEvent.click(
        screen.getByRole("button", { name: t("files.bulk.download") }),
      );

      expect(
        await screen.findByText(t("files.error.notFound")),
      ).toBeInTheDocument();
    },
  );
});

describe("ServerFilesTab drag-and-drop file organization", () => {
  function internalDataTransfer(paths: string[]): DataTransfer {
    const data: Record<string, string> = {
      "application/x-file-move": JSON.stringify(paths),
    };
    return {
      types: ["application/x-file-move"],
      getData: (type: string) => data[type] ?? "",
      setData: (type: string, value: string) => {
        data[type] = value;
      },
      effectAllowed: "move",
      files: [] as unknown as FileList,
    } as unknown as DataTransfer;
  }

  it("moves a file into a folder on drop", async () => {
    routeGet({
      detail: server(),
      list: listing([
        { name: "world", kind: "directory" },
        { name: "readme.txt", kind: "file" },
      ]),
    });
    mockApi.post.mockResolvedValue(undefined);
    renderPage();
    await openFiles();
    await screen.findByText(/readme\.txt/);

    const folderBtn = screen.getByText(/world/).closest("li") as HTMLElement;
    const dt = internalDataTransfer(["readme.txt"]);

    fireEvent.dragOver(folderBtn, { dataTransfer: dt });
    fireEvent.drop(folderBtn, { dataTransfer: dt });

    await waitFor(() => expect(mockApi.post).toHaveBeenCalled());
    const [url, init] = mockApi.post.mock.calls[0];
    expect(url).toBe(`${FILES_BASE}/rename`);
    expect(JSON.parse((init as { body: string }).body)).toEqual({
      from: "readme.txt",
      to: "world/readme.txt",
    });
  });

  it("moves a file to root via breadcrumb drop", async () => {
    mockApi.get.mockImplementation((path: string) => {
      if (path.includes("path=config") && path.includes("list=")) {
        return Promise.resolve(
          listing([{ name: "settings.yml", kind: "file" }]),
        );
      }
      if (path.includes("/files?path=")) {
        return Promise.resolve(
          listing([{ name: "config", kind: "directory" }]),
        );
      }
      return Promise.resolve(server());
    });
    mockApi.post.mockResolvedValue(undefined);
    renderPage();
    await openFiles();

    fireEvent.click(await screen.findByText(/config/));
    await screen.findByText(/settings\.yml/);

    const rootCrumb = screen.getByRole("button", { name: "survival" });
    const dt = internalDataTransfer(["config/settings.yml"]);

    fireEvent.dragOver(rootCrumb, { dataTransfer: dt });
    fireEvent.drop(rootCrumb, { dataTransfer: dt });

    await waitFor(() => expect(mockApi.post).toHaveBeenCalled());
    const renameCalls = mockApi.post.mock.calls.filter(
      (call) => call[0] === `${FILES_BASE}/rename`,
    );
    expect(renameCalls.length).toBe(1);
    expect(JSON.parse(renameCalls[0][1].body)).toEqual({
      from: "config/settings.yml",
      to: "settings.yml",
    });
  });

  it("moves multiple selected items on drop", async () => {
    routeGet({
      detail: server(),
      list: listing([
        { name: "world", kind: "directory" },
        { name: "a.txt", kind: "file" },
        { name: "b.txt", kind: "file" },
      ]),
    });
    mockApi.post.mockResolvedValue(undefined);
    renderPage();
    await openFiles();
    await screen.findByText(/a\.txt/);

    fireEvent.click(screen.getByRole("checkbox", { name: "a.txt" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "b.txt" }), {
      ctrlKey: true,
    });

    const folderRow = screen.getByText(/world/).closest("li") as HTMLElement;
    const dt = internalDataTransfer(["a.txt", "b.txt"]);

    fireEvent.drop(folderRow, { dataTransfer: dt });

    await waitFor(() => expect(mockApi.post).toHaveBeenCalledTimes(2));
    const calls = mockApi.post.mock.calls;
    expect(JSON.parse(calls[0][1].body)).toEqual({
      from: "a.txt",
      to: "world/a.txt",
    });
    expect(JSON.parse(calls[1][1].body)).toEqual({
      from: "b.txt",
      to: "world/b.txt",
    });
  });

  it("makes no rename call when a folder is dropped onto itself", async () => {
    routeGet({
      detail: server(),
      list: listing([
        { name: "world", kind: "directory" },
        { name: "readme.txt", kind: "file" },
      ]),
    });
    mockApi.post.mockResolvedValue(undefined);
    renderPage();
    await openFiles();
    await screen.findByText(/world/);

    // Drop the "world" folder onto itself, which would otherwise move "world"
    // to "world/world".
    const folderRow = screen.getByText(/world/).closest("li") as HTMLElement;
    const dt = internalDataTransfer(["world"]);

    fireEvent.dragOver(folderRow, { dataTransfer: dt });
    fireEvent.drop(folderRow, { dataTransfer: dt });

    // Let any async move settle: no rename call and no toast.
    await act(async () => {
      await Promise.resolve();
    });
    expect(mockApi.post).not.toHaveBeenCalled();
    expect(screen.queryByText(t("files.moved"))).not.toBeInTheDocument();
  });

  it("skips the drop-target folder but moves the other selected items", async () => {
    routeGet({
      detail: server(),
      list: listing([
        { name: "world", kind: "directory" },
        { name: "a.txt", kind: "file" },
      ]),
    });
    mockApi.post.mockResolvedValue(undefined);
    renderPage();
    await openFiles();
    await screen.findByText(/a\.txt/);

    // Select the drop-target folder and a file, then drop the selection onto
    // the folder: only the file should move, the folder's self-drop is skipped.
    fireEvent.click(screen.getByRole("checkbox", { name: "world" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "a.txt" }), {
      ctrlKey: true,
    });

    const folderRow = screen.getByText(/world/).closest("li") as HTMLElement;
    const dt = internalDataTransfer(["world", "a.txt"]);
    fireEvent.drop(folderRow, { dataTransfer: dt });

    await waitFor(() => expect(mockApi.post).toHaveBeenCalledTimes(1));
    expect(JSON.parse(mockApi.post.mock.calls[0][1].body)).toEqual({
      from: "a.txt",
      to: "world/a.txt",
    });
  });

  it("shows a conflict error on 409", async () => {
    routeGet({
      detail: server(),
      list: listing([
        { name: "world", kind: "directory" },
        { name: "readme.txt", kind: "file" },
      ]),
    });
    mockApi.post.mockRejectedValue(
      new ApiError(409, { reason: "destination_exists" }),
    );
    renderPage();
    await openFiles();
    await screen.findByText(/readme\.txt/);

    const folderRow = screen.getByText(/world/).closest("li") as HTMLElement;
    const dt = internalDataTransfer(["readme.txt"]);

    fireEvent.drop(folderRow, { dataTransfer: dt });

    expect(
      await screen.findByText(
        t("files.error.moveConflict", { name: "readme.txt" }),
      ),
    ).toBeInTheDocument();
  });

  it("does not make rows draggable when canEdit is false", async () => {
    mockCan = (code) => code !== "file:edit";
    routeGet({
      detail: server(),
      list: listing([{ name: "a.txt", kind: "file" }]),
    });
    renderPage();
    await openFiles();
    await screen.findByText(/a\.txt/);

    const row = screen.getByText(/a\.txt/).closest("li") as HTMLElement;
    expect(row).not.toHaveAttribute("draggable", "true");
  });

  it("does not make rows draggable when server is running", async () => {
    routeGet({
      detail: server({ observed_state: "running", desired_state: "running" }),
      list: listing([{ name: "a.txt", kind: "file" }]),
    });
    renderPage();
    await openFiles();
    await screen.findByText(/a\.txt/);

    const row = screen.getByText(/a\.txt/).closest("li") as HTMLElement;
    expect(row).not.toHaveAttribute("draggable", "true");
  });

  it("does not show upload overlay for internal drags", async () => {
    routeGet({
      detail: server(),
      list: listing([{ name: "a.txt", kind: "file" }]),
    });
    renderPage();
    await openFiles();
    await screen.findByText(/a\.txt/);

    const tree = document.querySelector(".file-tree") as HTMLElement;
    const dt = internalDataTransfer(["a.txt"]);

    fireEvent.dragEnter(tree, { dataTransfer: dt });

    expect(screen.queryByText(t("files.dropZone"))).not.toBeInTheDocument();
  });
});

describe("Keyboard shortcuts", () => {
  it.each([
    ["Ctrl+A", { ctrlKey: true }],
    ["Cmd+A", { metaKey: true }],
  ])("%s selects all items", async (_shortcut, modifier) => {
    routeGet({
      detail: server(),
      list: listing([
        { name: "a.txt", kind: "file" },
        { name: "b.txt", kind: "file" },
      ]),
    });
    renderPage();
    await openFiles();
    await screen.findByText(/a\.txt/);

    fireEvent.keyDown(document, { key: "a", ...modifier });

    await waitFor(() => {
      expect(screen.getByRole("checkbox", { name: "a.txt" })).toBeChecked();
      expect(screen.getByRole("checkbox", { name: "b.txt" })).toBeChecked();
    });
  });

  it("Escape clears selection", async () => {
    routeGet({
      detail: server(),
      list: listing([{ name: "a.txt", kind: "file" }]),
    });
    renderPage();
    await openFiles();
    await screen.findByText(/a\.txt/);

    fireEvent.click(screen.getByRole("checkbox", { name: "a.txt" }));
    expect(screen.getByRole("checkbox", { name: "a.txt" })).toBeChecked();

    fireEvent.keyDown(document, { key: "Escape" });

    await waitFor(() =>
      expect(screen.getByRole("checkbox", { name: "a.txt" })).not.toBeChecked(),
    );
  });

  it("Escape that another handler took leaves the selection", async () => {
    routeGet({
      detail: server(),
      list: listing([{ name: "a.txt", kind: "file" }]),
    });
    renderPage();
    await openFiles();
    await screen.findByText(/a\.txt/);
    fireEvent.click(screen.getByRole("checkbox", { name: "a.txt" }));
    // As the stop menu's Escape is when its listener ran first and closed
    // the menu.
    const take = (e: KeyboardEvent) => e.preventDefault();
    document.addEventListener("keydown", take, true);

    fireEvent.keyDown(document.body, { key: "Escape" });

    document.removeEventListener("keydown", take, true);
    expect(screen.getByRole("checkbox", { name: "a.txt" })).toBeChecked();
  });

  // A key the IME is composing with is the IME's, not a file command.
  it.each([{ isComposing: true }, { keyCode: 229 }])(
    "Escape the IME is composing with leaves the selection (%o)",
    async (composing) => {
      routeGet({
        detail: server(),
        list: listing([{ name: "a.txt", kind: "file" }]),
      });
      renderPage();
      await openFiles();
      await screen.findByText(/a\.txt/);
      fireEvent.click(screen.getByRole("checkbox", { name: "a.txt" }));

      const notPrevented = fireEvent.keyDown(document.body, {
        key: "Escape",
        ...composing,
      });

      expect(screen.getByRole("checkbox", { name: "a.txt" })).toBeChecked();
      expect(notPrevented).toBe(true);
    },
  );

  it.each([{ isComposing: true }, { keyCode: 229 }])(
    "Delete the IME is composing with opens no delete confirm (%o)",
    async (composing) => {
      routeGet({
        detail: server(),
        list: listing([{ name: "a.txt", kind: "file" }]),
      });
      renderPage();
      await openFiles();
      await screen.findByText(/a\.txt/);
      fireEvent.click(screen.getByRole("checkbox", { name: "a.txt" }));

      const notPrevented = fireEvent.keyDown(document.body, {
        key: "Delete",
        ...composing,
      });

      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
      expect(notPrevented).toBe(true);
    },
  );

  it("Escape in the stop menu closes it and leaves the selection", async () => {
    await openFilesThenHold([{ name: "readme.txt", kind: "file" }]);
    fireEvent.click(screen.getByRole("checkbox", { name: "readme.txt" }));
    fireEvent.click(
      screen.getByRole("button", { name: `${t("serverDetail.stop")} ▾` }),
    );

    fireEvent.keyDown(document.activeElement as HTMLElement, { key: "Escape" });

    expect(screen.queryByRole("menu")).not.toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: "readme.txt" })).toBeChecked();
  });

  it("Escape with focus outside the open stop menu closes it and leaves the selection", async () => {
    await openFilesThenHold([{ name: "readme.txt", kind: "file" }]);
    fireEvent.click(screen.getByRole("checkbox", { name: "readme.txt" }));
    fireEvent.click(
      screen.getByRole("button", { name: `${t("serverDetail.stop")} ▾` }),
    );
    // Focus gone from the menu, as after a Tab out of it.
    (document.activeElement as HTMLElement).blur();

    // Handled, so a Files listener that runs once the menu has closed leaves it
    // alone.
    expect(fireEvent.keyDown(document.body, { key: "Escape" })).toBe(false);
    expect(screen.queryByRole("menu")).not.toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: "readme.txt" })).toBeChecked();
  });

  // Only the context menu and the stop menu count: another menu in the page,
  // one that stays mounted while hidden or one an extension adds, leaves the
  // shortcuts working.
  it("Delete opens the delete confirm with an unrelated menu in the page", async () => {
    routeGet({
      detail: server(),
      list: listing([{ name: "a.txt", kind: "file" }]),
    });
    renderPage();
    await openFiles();
    await screen.findByText(/a\.txt/);
    fireEvent.click(screen.getByRole("checkbox", { name: "a.txt" }));
    const other = document.createElement("div");
    other.setAttribute("role", "menu");
    document.body.append(other);
    try {
      fireEvent.keyDown(document, { key: "Delete" });

      expect(screen.getByRole("dialog")).toHaveTextContent(
        t("files.delete.dialogTitle"),
      );
    } finally {
      other.remove();
    }
  });

  it.each(["Delete", "Backspace"])(
    "%s opens and cancels delete confirmation for a selected item",
    async (key) => {
      routeGet({
        detail: server(),
        list: listing([{ name: "a.txt", kind: "file" }]),
      });
      renderPage();
      await openFiles();
      await screen.findByText(/a\.txt/);

      fireEvent.click(screen.getByRole("checkbox", { name: "a.txt" }));
      fireEvent.keyDown(document, { key });

      await screen.findByText(t("files.delete.dialogTitle"));
      fireEvent.click(screen.getByRole("button", { name: t("common.cancel") }));

      await waitFor(() =>
        expect(
          screen.queryByText(t("files.delete.dialogTitle")),
        ).not.toBeInTheDocument(),
      );
    },
  );

  it("Delete does nothing when no items are selected", async () => {
    routeGet({
      detail: server(),
      list: listing([{ name: "a.txt", kind: "file" }]),
    });
    renderPage();
    await openFiles();
    await screen.findByText(/a\.txt/);

    fireEvent.keyDown(document, { key: "Delete" });

    expect(
      screen.queryByText(t("files.delete.dialogTitle")),
    ).not.toBeInTheDocument();
  });

  it("Delete does nothing when server is running", async () => {
    routeGet({
      detail: server({ observed_state: "running", desired_state: "running" }),
      list: listing([{ name: "a.txt", kind: "file" }]),
    });
    renderPage();
    await openFiles();
    await screen.findByText(/a\.txt/);

    // A running server's rows can still be selected: the checkboxes need only
    // file:edit.
    fireEvent.click(screen.getByRole("checkbox", { name: "a.txt" }));

    fireEvent.keyDown(document, { key: "Delete" });

    expect(
      screen.queryByText(t("files.delete.dialogTitle")),
    ).not.toBeInTheDocument();
  });

  // A click on the row's checkbox focuses it, so a browser fires the keys that
  // follow at the checkbox.
  it("F2 and Delete at the row's focused checkbox open Rename and the delete confirm", async () => {
    routeGet({
      detail: server(),
      list: listing([{ name: "readme.txt", kind: "file" }]),
    });
    renderPage();
    await openFiles();
    await screen.findByText(/readme\.txt/);

    const box = screen.getByRole("checkbox", { name: "readme.txt" });
    fireEvent.click(box);
    box.focus();

    fireEvent.keyDown(box, { key: "F2" });

    await screen.findByText(t("files.newName"));
    fireEvent.click(screen.getByRole("button", { name: t("common.cancel") }));

    await waitFor(() =>
      expect(screen.queryByText(t("files.newName"))).not.toBeInTheDocument(),
    );

    fireEvent.keyDown(box, { key: "Delete" });

    await screen.findByText(t("files.delete.dialogTitle"));
  });

  it("F2 does nothing when multiple items are selected", async () => {
    routeGet({
      detail: server(),
      list: listing([
        { name: "a.txt", kind: "file" },
        { name: "b.txt", kind: "file" },
      ]),
    });
    renderPage();
    await openFiles();
    await screen.findByText(/a\.txt/);

    fireEvent.keyDown(document, { key: "a", ctrlKey: true });

    fireEvent.keyDown(document, { key: "F2" });

    expect(screen.queryByText(t("files.newName"))).not.toBeInTheDocument();
  });

  it("keyboard shortcuts are suppressed when typing in an input", async () => {
    routeGet({
      detail: server(),
      list: listing([{ name: "a.txt", kind: "file" }]),
    });
    renderPage();
    await openFiles();
    await screen.findByText(/a\.txt/);

    const searchInput = screen.getByRole("searchbox");

    // The field's own select-all, not the list's.
    fireEvent.keyDown(searchInput, { key: "a", ctrlKey: true });

    expect(screen.getByRole("checkbox", { name: "a.txt" })).not.toBeChecked();
  });

  it("Escape on context menu dismisses menu but preserves selection", async () => {
    routeGet({
      detail: server(),
      list: listing([{ name: "readme.txt", kind: "file" }]),
    });
    renderPage();
    await openFiles();
    await screen.findByText(/readme\.txt/);

    fireEvent.click(screen.getByRole("checkbox", { name: "readme.txt" }));
    expect(screen.getByRole("checkbox", { name: "readme.txt" })).toBeChecked();

    const row = screen.getByText(/readme\.txt/).closest("li") as HTMLElement;
    fireEvent.contextMenu(row, { clientX: 100, clientY: 200 });
    expect(screen.getByRole("menu")).toBeInTheDocument();

    // Escape closes the menu and keeps the selection.
    fireEvent.keyDown(document, { key: "Escape" });

    await waitFor(() =>
      expect(screen.queryByRole("menu")).not.toBeInTheDocument(),
    );
    expect(screen.getByRole("checkbox", { name: "readme.txt" })).toBeChecked();
  });

  // An Escape that cancels an IME conversion is the IME's.
  it.each([{ isComposing: true }, { keyCode: 229 }])(
    "Escape the IME is composing with leaves the context menu open and passes on (%o)",
    async (composing) => {
      routeGet({
        detail: server(),
        list: listing([{ name: "readme.txt", kind: "file" }]),
      });
      renderPage();
      await openFiles();
      await screen.findByText(/readme\.txt/);
      const row = screen.getByText(/readme\.txt/).closest("li") as HTMLElement;
      fireEvent.contextMenu(row, { clientX: 100, clientY: 200 });
      const onDocumentKeyDown = vi.fn();
      document.addEventListener("keydown", onDocumentKeyDown);
      try {
        const notPrevented = fireEvent.keyDown(document.body, {
          key: "Escape",
          ...composing,
        });

        expect(screen.getByRole("menu")).toBeInTheDocument();
        expect(onDocumentKeyDown).toHaveBeenCalledTimes(1);
        expect(notPrevented).toBe(true);
      } finally {
        document.removeEventListener("keydown", onDocumentKeyDown);
      }
    },
  );
});

// A key pressed while a modal is open is the dialog's: the listing behind it
// neither acts on its selection nor takes the key from the browser.
describe("Keyboard shortcuts with a modal open", () => {
  // Opens the bulk delete confirm over a listing with a.txt selected and b.txt
  // not, and returns the dialog, which holds focus.
  async function openConfirmOverSelection({ copyFirst = false } = {}) {
    routeGet({
      detail: server(),
      list: listing([
        { name: "a.txt", kind: "file" },
        { name: "b.txt", kind: "file" },
      ]),
    });
    renderPage();
    await openFiles();
    await screen.findByText(/a\.txt/);
    fireEvent.click(screen.getByRole("checkbox", { name: "a.txt" }));
    if (copyFirst) {
      fireEvent.keyDown(document, { key: "c", ctrlKey: true });
      await screen.findByText(t("files.copied"));
    }
    fireEvent.click(
      screen.getByRole("button", { name: t("files.bulk.delete") }),
    );
    const dialog = screen.getByRole("dialog");
    expect(document.activeElement).toBe(dialog);
    return dialog;
  }

  it.each(["ArrowDown", "ArrowUp"])(
    "%s leaves focus in the dialog",
    async (key) => {
      const dialog = await openConfirmOverSelection();

      expect(fireEvent.keyDown(dialog, { key })).toBe(true);
      expect(document.activeElement).toBe(dialog);
    },
  );

  it.each(["Delete", "Backspace"])(
    "%s opens no delete confirm for the selection behind",
    async (key) => {
      const dialog = await openConfirmOverSelection();

      expect(fireEvent.keyDown(dialog, { key })).toBe(true);
      expect(screen.getAllByRole("dialog")).toHaveLength(1);
    },
  );

  it("F2 opens no rename dialog for the selection behind", async () => {
    const dialog = await openConfirmOverSelection();

    expect(fireEvent.keyDown(dialog, { key: "F2" })).toBe(true);
    expect(screen.getAllByRole("dialog")).toHaveLength(1);
  });

  it("Ctrl+A selects nothing behind", async () => {
    const dialog = await openConfirmOverSelection();

    expect(fireEvent.keyDown(dialog, { key: "a", ctrlKey: true })).toBe(true);
    expect(screen.getByRole("checkbox", { name: "b.txt" })).not.toBeChecked();
  });

  it("Ctrl+C copies nothing from behind", async () => {
    const dialog = await openConfirmOverSelection();

    expect(fireEvent.keyDown(dialog, { key: "c", ctrlKey: true })).toBe(true);
    expect(screen.queryByText(t("files.copied"))).not.toBeInTheDocument();
  });

  it("Ctrl+V pastes nothing behind", async () => {
    const dialog = await openConfirmOverSelection({ copyFirst: true });

    expect(fireEvent.keyDown(dialog, { key: "v", ctrlKey: true })).toBe(true);
    // A paste over a.txt would first ask to overwrite it.
    expect(screen.getAllByRole("dialog")).toHaveLength(1);
    expect(mockDownload.fetchFileBlob).not.toHaveBeenCalled();
  });

  it.each<[string, Partial<KeyboardEventInit>]>([
    ["Delete", { key: "Delete" }],
    ["Ctrl+A", { key: "a", ctrlKey: true }],
    ["ArrowDown", { key: "ArrowDown" }],
  ])("%s from outside the dialog does nothing", async (_name, init) => {
    await openConfirmOverSelection();
    // Focus left on the page body, as after a click on a toast's text.
    (document.activeElement as HTMLElement).blur();
    expect(document.activeElement).toBe(document.body);

    expect(fireEvent.keyDown(document.body, init)).toBe(true);
    expect(screen.getAllByRole("dialog")).toHaveLength(1);
    expect(screen.getByRole("checkbox", { name: "b.txt" })).not.toBeChecked();
    expect(document.activeElement).toBe(document.body);
  });

  // Drops a file over readme.txt, which opens the overwrite prompt over an
  // open menu: a drop is neither a click nor a pointer-down, so the menu stays.
  function dropOverwrite() {
    const tree = document.querySelector(".file-tree") as HTMLElement;
    fireEvent.drop(tree, {
      dataTransfer: {
        files: [new File(["new"], "readme.txt")],
        types: ["Files"],
      },
    });
  }

  it("Escape closes the dialog and keeps the selection behind", async () => {
    const dialog = await openConfirmOverSelection();

    fireEvent.keyDown(dialog, { key: "Escape" });

    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: "a.txt" })).toBeChecked();
  });

  it("Escape closes a dialog opened over the context menu, not the menu", async () => {
    routeGet({
      detail: server(),
      list: listing([{ name: "readme.txt", kind: "file" }]),
    });
    renderPage();
    await openFiles();
    await screen.findByText(/readme\.txt/);
    const row = screen.getByText(/readme\.txt/).closest("li") as HTMLElement;
    fireEvent.contextMenu(row, { clientX: 100, clientY: 200 });
    dropOverwrite();
    const dialog = await screen.findByRole("dialog");
    // The drop opens the prompt outside act, so the dialog shows before its
    // effect has put it on the stack; it takes focus in that effect.
    await waitFor(() => expect(dialog).toHaveFocus());

    fireEvent.keyDown(dialog, { key: "Escape" });

    // The prompt closes once its upload loop hears the cancel.
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    expect(screen.getByRole("menu")).toBeInTheDocument();
  });

  // No drop is taken while the stop menu shows: Stop shows only while a Worker
  // is assigned or under a running intent, and no at-rest write is offered
  // then. ServerDetailPage.test.tsx pins an Escape over the stop menu.
});

// A key pressed while the file context menu or the stop menu is open is the
// menu's: the listing neither acts on its selection nor takes the key from
// the browser.
describe.each(["context", "stop"])(
  "Keyboard shortcuts with the %s menu open",
  (menu) => {
    // Opens the menu over a listing with a.txt selected and b.txt not, and
    // returns what holds focus: the stop menu's first item, or the page body,
    // where the context menu leaves it.
    async function openMenuOverSelection({ copyFirst = false } = {}) {
      const entries = [
        { name: "a.txt", kind: "file" as const },
        { name: "b.txt", kind: "file" as const },
      ];
      if (menu === "stop") {
        await openFilesThenHold(entries);
      } else {
        // The context menu needs no Worker, so its server is released and every
        // shortcut would act.
        routeGet({ detail: server(), list: listing(entries) });
        renderPage();
        await openFiles();
        await screen.findByText(/a\.txt/);
      }
      fireEvent.click(screen.getByRole("checkbox", { name: "a.txt" }));
      if (copyFirst) {
        fireEvent.keyDown(document, { key: "c", ctrlKey: true });
        await screen.findByText(t("files.copied"));
      }
      if (menu === "context") {
        const row = screen.getByText(/a\.txt/).closest("li") as HTMLElement;
        fireEvent.contextMenu(row, { clientX: 100, clientY: 200 });
      } else {
        fireEvent.click(
          screen.getByRole("button", { name: `${t("serverDetail.stop")} ▾` }),
        );
      }
      expect(screen.getByRole("menu")).toBeInTheDocument();
      return document.activeElement as HTMLElement;
    }

    // Under the stop menu the server offers no at-rest write, so the hold
    // already turns the write keys off; they pin the context menu alone.
    if (menu === "context") {
      it.each(["Delete", "Backspace"])(
        "%s opens no delete confirm",
        async (key) => {
          const focused = await openMenuOverSelection();

          expect(fireEvent.keyDown(focused, { key })).toBe(true);
          expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
          expect(screen.getByRole("menu")).toBeInTheDocument();
        },
      );

      it("F2 opens no rename dialog", async () => {
        const focused = await openMenuOverSelection();

        expect(fireEvent.keyDown(focused, { key: "F2" })).toBe(true);
        expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
        expect(screen.getByRole("menu")).toBeInTheDocument();
      });

      it("Ctrl+V pastes nothing", async () => {
        const focused = await openMenuOverSelection({ copyFirst: true });

        expect(fireEvent.keyDown(focused, { key: "v", ctrlKey: true })).toBe(
          true,
        );
        // A paste over a.txt would first ask to overwrite it.
        expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
        expect(mockDownload.fetchFileBlob).not.toHaveBeenCalled();
        expect(screen.getByRole("menu")).toBeInTheDocument();
      });
    }

    it("Ctrl+A selects nothing", async () => {
      const focused = await openMenuOverSelection();

      expect(fireEvent.keyDown(focused, { key: "a", ctrlKey: true })).toBe(
        true,
      );
      expect(screen.getByRole("checkbox", { name: "b.txt" })).not.toBeChecked();
      expect(screen.getByRole("menu")).toBeInTheDocument();
    });

    it("Ctrl+C copies nothing", async () => {
      const focused = await openMenuOverSelection();

      expect(fireEvent.keyDown(focused, { key: "c", ctrlKey: true })).toBe(
        true,
      );
      expect(screen.queryByText(t("files.copied"))).not.toBeInTheDocument();
      expect(screen.getByRole("menu")).toBeInTheDocument();
    });

    // The stop menu takes the arrows itself, and puts focus back on its item
    // after the key, so a move to a row shows only as a visit.
    it.each(["ArrowDown", "ArrowUp"])(
      "%s moves no focus to a file row",
      async (key) => {
        const focused = await openMenuOverSelection();
        const list = document.querySelector(".file-list");
        expect(list).toBeInTheDocument();
        const onRowFocus = vi.fn();
        list?.addEventListener("focusin", onRowFocus);

        fireEvent.keyDown(focused, { key });

        expect(onRowFocus).not.toHaveBeenCalled();
        expect(screen.getByRole("menu")).toBeInTheDocument();
      },
    );
  },
);

describe("ServerFilesTab navigation history", () => {
  it("goes back to root and then forward to the previous directory, keeping the focus on each (#6199)", async () => {
    mockApi.get.mockImplementation((path: string) => {
      if (path.includes("path=world") && path.includes("list=")) {
        return Promise.resolve(listing([{ name: "level.dat", kind: "file" }]));
      }
      if (path.includes("/files?path=") && path.includes("list=")) {
        return Promise.resolve(listing([{ name: "world", kind: "directory" }]));
      }
      return Promise.resolve(server());
    });
    renderPage();
    await openFiles();

    fireEvent.click(await screen.findByText(/world/));
    await screen.findByText(/level\.dat/);

    // Each button disables itself at its end of the history. The browser
    // takes the focus off a natively disabled control, so each stays enabled
    // and aria-disabled while it holds the focus.
    const backBtn = screen.getByRole("button", { name: t("files.nav.back") });
    act(() => backBtn.focus());
    fireEvent.click(backBtn);
    await screen.findByText(/world/);
    expect(backBtn).toHaveFocus();
    expect(backBtn).toHaveAttribute("aria-disabled", "true");
    expect(backBtn).toBeEnabled();

    const fwdBtn = screen.getByRole("button", {
      name: t("files.nav.forward"),
    });
    expect(fwdBtn).not.toBeDisabled();

    act(() => fwdBtn.focus());
    fireEvent.click(fwdBtn);
    await waitFor(() =>
      expect(mockApi.get).toHaveBeenCalledWith(
        `${FILES_BASE}?path=world&list=true`,
        { signal: expect.any(AbortSignal) },
      ),
    );
    await screen.findByText(/level\.dat/);
    expect(fwdBtn).toHaveFocus();
    expect(fwdBtn).toHaveAttribute("aria-disabled", "true");
    expect(fwdBtn).toBeEnabled();
  });
});

describe("ServerFilesTab unsaved changes guard", () => {
  it.each<[string, () => unknown]>([
    [
      "a click on another tab",
      () =>
        fireEvent.click(
          screen.getByRole("tab", { name: t("serverDetail.tab.console") }),
        ),
    ],
    // Past the entry the file's opening pushed, to the Overview tab.
    ["the browser's Back out of the tab", () => browserGo(-2)],
  ])("asks before %s drops the draft (#5463)", async (_name, leave) => {
    routeGet({
      detail: server(),
      list: listing([{ name: "a.txt", kind: "file" }]),
      content: { path: "a.txt", content_base64: encodeUtf8Base64("old") },
    });
    renderPageInBrowser();
    await openFiles();
    fireEvent.click(await screen.findByText(/a\.txt/));
    const editor = await screen.findByLabelText(t("files.editorLabel"));
    fireEvent.change(editor, { target: { value: "DRAFT" } });

    await leave();
    await screen.findByText(t("files.unsaved.title"));
    fireEvent.click(screen.getByRole("button", { name: t("common.cancel") }));
    expect(screen.queryByText(t("files.unsaved.title"))).toBeNull();
    expect(screen.getByLabelText(t("files.editorLabel"))).toHaveValue("DRAFT");

    await leave();
    await screen.findByText(t("files.unsaved.title"));
    fireEvent.click(
      screen.getByRole("button", { name: t("files.unsaved.discard") }),
    );
    await waitFor(() =>
      expect(screen.queryByLabelText(t("files.editorLabel"))).toBeNull(),
    );
    expect(
      screen.getByRole("tab", { name: t("serverDetail.tab.files") }),
    ).toHaveAttribute("aria-selected", "false");
  });

  it("navigates on confirm and discards the draft", async () => {
    mockApi.get.mockImplementation((path: string) => {
      if (path.includes("path=world") && path.includes("list=")) {
        return Promise.resolve(listing([{ name: "level.dat", kind: "file" }]));
      }
      if (path.includes("/files?path=") && !path.includes("list=")) {
        return Promise.resolve({
          path: "server.properties",
          content_base64: encodeUtf8Base64("motd=hello\n"),
        });
      }
      if (path.includes("/files?path=")) {
        return Promise.resolve(
          listing([
            { name: "world", kind: "directory" },
            { name: "server.properties", kind: "file" },
          ]),
        );
      }
      return Promise.resolve(server());
    });
    renderPage();
    await openFiles();

    fireEvent.click(await screen.findByText(/server\.properties/));
    const editor = await screen.findByLabelText(t("files.editorLabel"));
    fireEvent.change(editor, { target: { value: "motd=changed\n" } });

    fireEvent.click(screen.getByText(/world/));
    await screen.findByText(t("files.unsaved.title"));

    fireEvent.click(
      screen.getByRole("button", { name: t("files.unsaved.discard") }),
    );

    await waitFor(() =>
      expect(mockApi.get).toHaveBeenCalledWith(
        `${FILES_BASE}?path=world&list=true`,
        { signal: expect.any(AbortSignal) },
      ),
    );
    expect(
      screen.queryByText(t("files.unsaved.title")),
    ).not.toBeInTheDocument();
  });

  it("keeps the file open on cancel", async () => {
    mockApi.get.mockImplementation((path: string) => {
      if (path.includes("/files?path=") && !path.includes("list=")) {
        return Promise.resolve({
          path: "server.properties",
          content_base64: encodeUtf8Base64("motd=hello\n"),
        });
      }
      if (path.includes("/files?path=")) {
        return Promise.resolve(
          listing([
            { name: "world", kind: "directory" },
            { name: "server.properties", kind: "file" },
          ]),
        );
      }
      return Promise.resolve(server());
    });
    renderPage();
    await openFiles();

    fireEvent.click(await screen.findByText(/server\.properties/));
    const editor = await screen.findByLabelText(t("files.editorLabel"));
    fireEvent.change(editor, { target: { value: "motd=changed\n" } });

    fireEvent.click(screen.getByText(/world/));
    await screen.findByText(t("files.unsaved.title"));

    fireEvent.click(screen.getByRole("button", { name: t("common.cancel") }));

    await waitFor(() =>
      expect(
        screen.queryByText(t("files.unsaved.title")),
      ).not.toBeInTheDocument(),
    );
    expect(screen.getByLabelText(t("files.editorLabel"))).toBeInTheDocument();
  });
});

describe("ServerFilesTab overwrite confirmation", () => {
  it("uploads the file when user clicks overwrite", async () => {
    routeGet({
      detail: server(),
      list: listing([{ name: "readme.txt", kind: "file" }]),
    });
    mockPostFormWithProgress.mockResolvedValue(undefined);
    renderPage();
    await openFiles();
    await screen.findByText(/readme\.txt/);

    const row = screen.getByText(/readme\.txt/).closest("li") as HTMLElement;
    fireEvent.contextMenu(row, { clientX: 100, clientY: 200 });
    fireEvent.click(
      screen.getByRole("menuitem", { name: t("files.contextMenu.upload") }),
    );

    const file = new File(["new"], "readme.txt");
    fireEvent.change(screen.getByLabelText(t("files.contextMenu.upload")), {
      target: { files: [file] },
    });

    await screen.findByText(t("files.overwrite.title"));
    fireEvent.click(
      screen.getByRole("button", { name: t("files.overwrite.overwrite") }),
    );

    await waitFor(() => expect(mockPostFormWithProgress).toHaveBeenCalled());
  });

  it.each([
    ["a paste", "is loading"],
    ["a drop", "is loading"],
    ["a paste", "failed to load"],
    ["a drop", "failed to load"],
  ])("refuses %s into a folder whose listing %s (#5571)", async (how, when) => {
    mockApi.get.mockImplementation((path: string) => {
      if (path.includes("path=sub&list=")) {
        return when === "is loading"
          ? new Promise(() => {})
          : Promise.reject(new ApiError(500, {}));
      }
      return Promise.resolve(
        path.includes("list=")
          ? listing([
              { name: "readme.txt", kind: "file" },
              { name: "sub", kind: "directory" },
            ])
          : server(),
      );
    });
    mockDownload.fetchFileBlob.mockResolvedValue(new Blob(["new"]));
    mockPostFormWithProgress.mockResolvedValue(undefined);
    renderPage();
    await openFiles();
    fireEvent.click(
      await screen.findByRole("checkbox", { name: "readme.txt" }),
    );
    fireEvent.keyDown(document, { key: "c", ctrlKey: true });
    fireEvent.click(screen.getByText(/sub/));
    await screen.findByText(
      t(when === "is loading" ? "files.loading" : "files.listError"),
    );

    if (how === "a paste") {
      fireEvent.keyDown(document, { key: "v", ctrlKey: true });
    } else {
      fireEvent.drop(document.querySelector(".file-tree") as HTMLElement, {
        dataTransfer: {
          files: [new File(["new"], "readme.txt")],
          types: ["Files"],
        },
      });
    }
    await screen.findByText(t("files.error.folderNotListed"));
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
    expect(mockPostFormWithProgress).not.toHaveBeenCalled();
  });

  // Open readme.txt beside a.zip. The API stores "new" in it on an upload.
  async function openReadme(stored = "new") {
    let text = "old";
    mockApi.get.mockImplementation((path: string) => {
      if (!path.includes("/files?path=")) return Promise.resolve(server());
      return Promise.resolve(
        path.includes("list=")
          ? listing([
              { name: "readme.txt", kind: "file" },
              { name: "a.zip", kind: "file" },
            ])
          : { path: "readme.txt", content_base64: encodeUtf8Base64(text) },
      );
    });
    mockPostFormWithProgress.mockImplementation(async () => {
      text = stored;
    });
    mockDownload.fetchFileBlob.mockResolvedValue(new Blob(["new"]));
    const { queryClient } = renderPage();
    await openFiles();
    fireEvent.click(await screen.findByText(/readme\.txt/));
    const editor = await screen.findByLabelText(t("files.editorLabel"));
    expect(editor).toHaveValue("old");
    return { editor, queryClient };
  }
  const overwrite = async () => {
    await screen.findByText(t("files.overwrite.title"));
    fireEvent.click(
      screen.getByRole("button", { name: t("files.overwrite.overwrite") }),
    );
  };
  const menuItem = (row: string, item: keyof typeof en) => {
    fireEvent.contextMenu(
      screen.getByRole("checkbox", { name: row }).closest("li") as HTMLElement,
    );
    fireEvent.click(screen.getByRole("menuitem", { name: t(item) }));
  };
  const pickReadme = () => {
    menuItem("readme.txt", "files.contextMenu.upload");
    fireEvent.change(screen.getByLabelText(t("files.contextMenu.upload")), {
      target: { files: [new File(["new"], "readme.txt")] },
    });
    return overwrite();
  };

  it.each<[string, () => unknown]>([
    [
      "a drop",
      () => {
        fireEvent.drop(document.querySelector(".file-tree") as HTMLElement, {
          dataTransfer: {
            files: [new File(["new"], "readme.txt")],
            types: ["Files"],
          },
        });
        return overwrite();
      },
    ],
    ["the Upload picker", pickReadme],
    [
      "a paste",
      () => {
        menuItem("readme.txt", "files.contextMenu.copy");
        menuItem("readme.txt", "files.contextMenu.paste");
        return overwrite();
      },
    ],
    ["Extract here", () => menuItem("a.zip", "files.contextMenu.extractHere")],
  ])(
    "reads the open file again after %s replaces it (#5460)",
    async (_name, replace) => {
      await openReadme();
      await replace();

      await waitFor(() =>
        expect(screen.getByLabelText(t("files.editorLabel"))).toHaveValue(
          "new",
        ),
      );
    },
  );

  it("asks about each file in turn when a paste and a drop both ask (#5574)", async () => {
    await openReadme();
    fireEvent.click(screen.getByRole("checkbox", { name: "readme.txt" }));
    fireEvent.keyDown(document, { key: "c", ctrlKey: true });
    fireEvent.keyDown(document, { key: "v", ctrlKey: true });
    const question = (name: string) =>
      screen.findByText(t("files.overwrite.body", { name }));
    await question("readme.txt");
    fireEvent.drop(document.querySelector(".file-tree") as HTMLElement, {
      dataTransfer: {
        files: [new File(["dropped"], "a.zip")],
        types: ["Files"],
      },
    });
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));

    await question("readme.txt");
    await overwrite();
    await question("a.zip");
    await overwrite();

    await waitFor(() =>
      expect(mockPostFormWithProgress).toHaveBeenCalledTimes(2),
    );
    expect(
      mockPostFormWithProgress.mock.calls.map(
        ([, form]) => ((form as FormData).get("file") as File).name,
      ),
    ).toEqual(["readme.txt", "a.zip"]);
    expect(screen.queryByText(t("files.overwrite.title"))).toBeNull();
  });

  // Drop new.txt with a second file whose request is held, so new.txt is stored
  // and the drop still runs.
  async function dropWithOneStored() {
    mockPostFormWithProgress
      .mockResolvedValueOnce(undefined)
      .mockImplementationOnce(() => new Promise(() => {}))
      .mockResolvedValue(undefined);
    fireEvent.drop(document.querySelector(".file-tree") as HTMLElement, {
      dataTransfer: {
        files: [new File(["1"], "new.txt"), new File(["b"], "zz.bin")],
        types: ["Files"],
      },
    });
    await waitFor(() =>
      expect(mockPostFormWithProgress).toHaveBeenCalledTimes(2),
    );
  }

  it("lists a file a running drop stored, and asks before an upload replaces it, whatever listing lands meanwhile (#5626)", async () => {
    const { queryClient } = await openReadme();
    await dropWithOneStored();
    // A read sent before the file was stored answers without it.
    await act(() =>
      queryClient.invalidateQueries({ queryKey: ["files", "list"] }),
    );
    expect(
      await screen.findByRole("button", { name: /new\.txt/ }),
    ).toBeInTheDocument();

    menuItem("a.zip", "files.contextMenu.upload");
    fireEvent.change(screen.getByLabelText(t("files.contextMenu.upload")), {
      target: { files: [new File(["2"], "new.txt")] },
    });
    expect(
      await screen.findByText(t("files.overwrite.body", { name: "new.txt" })),
    ).toBeInTheDocument();
    expect(mockPostFormWithProgress).toHaveBeenCalledTimes(2);
  });

  it("lists what a drop stores after the tab was left and opened again (#5626)", async () => {
    await openReadme();
    let stored = () => {};
    mockPostFormWithProgress
      .mockImplementationOnce(
        () =>
          new Promise<void>((resolve) => {
            stored = resolve;
          }),
      )
      .mockReturnValue(new Promise(() => {}));
    fireEvent.drop(document.querySelector(".file-tree") as HTMLElement, {
      dataTransfer: {
        files: [new File(["1"], "new.txt"), new File(["b"], "zz.bin")],
        types: ["Files"],
      },
    });
    await waitFor(() => expect(mockPostFormWithProgress).toHaveBeenCalled());
    fireEvent.click(
      screen.getByRole("tab", { name: t("serverDetail.tab.console") }),
    );
    expect(document.querySelector(".file-tree")).toBeNull();
    await openFiles();
    await screen.findByRole("button", { name: /a\.zip/ });

    await act(async () => stored());
    expect(
      await screen.findByRole("button", { name: /new\.txt/ }),
    ).toBeInTheDocument();
    menuItem("a.zip", "files.contextMenu.upload");
    fireEvent.change(screen.getByLabelText(t("files.contextMenu.upload")), {
      target: { files: [new File(["2"], "new.txt")] },
    });
    expect(
      await screen.findByText(t("files.overwrite.body", { name: "new.txt" })),
    ).toBeInTheDocument();
  });

  it("asks before a second drop merges into a folder a running drop is filling (#5626)", async () => {
    await openReadme();
    mockPostFormWithProgress.mockReturnValue(new Promise(() => {}));
    const drop = () => {
      const folder = new MockDataTransfer();
      let read = false;
      folder.addFile(new File([], ""), {
        isFile: false,
        isDirectory: true,
        name: "my-folder",
        createReader: () => ({
          readEntries: (cb) => {
            const entry = {
              isFile: true,
              isDirectory: false,
              name: "aa.txt",
              file: (resolve: (f: File) => void) =>
                resolve(new File(["a"], "aa.txt")),
            };
            const entries = read ? [] : [entry];
            read = true;
            cb(entries);
          },
        }),
      });
      fireEvent.drop(document.querySelector(".file-tree") as HTMLElement, {
        dataTransfer: folder,
      });
    };
    drop();
    await waitFor(() => expect(mockPostFormWithProgress).toHaveBeenCalled());

    drop();
    expect(
      await screen.findByText(t("files.overwrite.body", { name: "my-folder" })),
    ).toBeInTheDocument();
  });

  it("asks before a running paste replaces a file a drop stored meanwhile (#5626)", async () => {
    const { queryClient } = await openReadme();
    const listed = (...names: string[]) =>
      act(() => {
        queryClient.setQueryData(
          ["files", "list", CID, SID, ""],
          listing(names.map((name) => ({ name, kind: "file" }))),
        );
      });
    // new.txt is copied, then taken away.
    listed("a.zip", "new.txt", "readme.txt");
    for (const name of ["a.zip", "new.txt"]) {
      fireEvent.click(await screen.findByRole("checkbox", { name }));
    }
    fireEvent.keyDown(document, { key: "c", ctrlKey: true });
    await screen.findByText(t("files.copied"));
    listed("a.zip", "readme.txt");
    await waitFor(() =>
      expect(screen.queryByRole("checkbox", { name: "new.txt" })).toBeNull(),
    );
    fireEvent.keyDown(document, { key: "v", ctrlKey: true });
    await screen.findByText(t("files.overwrite.body", { name: "a.zip" }));
    await dropWithOneStored();
    await overwrite();

    expect(
      await screen.findByText(t("files.overwrite.body", { name: "new.txt" })),
    ).toBeInTheDocument();
    expect(mockPostFormWithProgress).toHaveBeenCalledTimes(3);
  });

  it("lets go of a paste's stored file when the tab was left at its question (#5626)", async () => {
    const { queryClient } = await openReadme();
    const listed = (...names: string[]) =>
      act(() => {
        queryClient.setQueryData(
          ["files", "list", CID, SID, ""],
          listing(names.map((name) => ({ name, kind: "file" }))),
        );
      });
    // new.txt is copied, then taken away.
    listed("a.zip", "new.txt", "readme.txt");
    for (const name of ["new.txt", "a.zip"]) {
      fireEvent.click(await screen.findByRole("checkbox", { name }));
    }
    fireEvent.keyDown(document, { key: "c", ctrlKey: true });
    await screen.findByText(t("files.copied"));
    listed("a.zip", "readme.txt");
    await waitFor(() =>
      expect(screen.queryByRole("checkbox", { name: "new.txt" })).toBeNull(),
    );
    fireEvent.keyDown(document, { key: "v", ctrlKey: true });
    await screen.findByText(t("files.overwrite.body", { name: "a.zip" }));
    await screen.findByRole("checkbox", { name: "new.txt" });

    fireEvent.click(
      screen.getByRole("tab", { name: t("serverDetail.tab.console") }),
    );
    await openFiles();
    await screen.findByRole("checkbox", { name: "a.zip" });
    // The read of the listing on the return answers without the file.
    await waitFor(() =>
      expect(screen.queryByRole("checkbox", { name: "new.txt" })).toBeNull(),
    );
  });

  it("reads the listing and the open file again after an extract that failed part way (#5573)", async () => {
    const { editor } = await openReadme();
    const stored = mockApi.get.getMockImplementation();
    fireEvent.change(editor, { target: { value: "DRAFT" } });
    mockPostFormWithProgress.mockImplementation(async () => {
      mockApi.get.mockImplementation((path: string) => {
        if (path.includes("list=")) {
          return Promise.resolve(
            listing([
              { name: "readme.txt", kind: "file" },
              { name: "new.txt", kind: "file" },
            ]),
          );
        }
        return path.includes("/files?path=")
          ? Promise.resolve({
              path: "readme.txt",
              content_base64: encodeUtf8Base64("EXTRACTED"),
            })
          : stored?.(path);
      });
      throw new ApiError(503, { reason: "storage_unavailable" });
    });
    menuItem("a.zip", "files.contextMenu.extractHere");

    await screen.findByText(t("files.changed.title"));
    expect(screen.getByText(/new\.txt/)).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", { name: t("files.unsaved.discard") }),
    );
    expect(screen.getByLabelText(t("files.editorLabel"))).toHaveValue(
      "EXTRACTED",
    );
  });

  it("asks before it drops the draft of an open file an upload replaced (#5460)", async () => {
    const { editor } = await openReadme();
    fireEvent.change(editor, { target: { value: "DRAFT" } });
    await pickReadme();

    await screen.findByText(t("files.changed.title"));
    expect(editor).toHaveValue("DRAFT");
    fireEvent.click(
      screen.getByRole("button", { name: t("files.unsaved.discard") }),
    );
    await waitFor(() =>
      expect(screen.getByLabelText(t("files.editorLabel"))).toHaveValue("new"),
    );
  });

  // Drop readme.txt and b.txt, and hold b.txt's upload until `finish`.
  async function dropTwo() {
    const upload = mockPostFormWithProgress.getMockImplementation();
    let finish = () => {};
    mockPostFormWithProgress
      .mockImplementationOnce(async () => upload?.())
      .mockImplementationOnce(
        () =>
          new Promise<void>((resolve) => {
            finish = resolve;
          }),
      );
    fireEvent.drop(document.querySelector(".file-tree") as HTMLElement, {
      dataTransfer: {
        files: [new File(["new"], "readme.txt"), new File(["b"], "b.txt")],
        types: ["Files"],
      },
    });
    await overwrite();
    await waitFor(() =>
      expect(mockPostFormWithProgress).toHaveBeenCalledTimes(2),
    );
    return () => act(async () => finish());
  }

  it("asks about the draft as its file lands, with the drop still running (#5485)", async () => {
    const { editor } = await openReadme();
    fireEvent.change(editor, { target: { value: "DRAFT" } });
    await dropTwo();

    expect(
      await screen.findByText(t("files.changed.title")),
    ).toBeInTheDocument();
  });

  // Type a draft, start an upload of its file, open another dialog, and let the
  // upload end.
  async function openDuringUpload(open: () => unknown) {
    const { editor, queryClient } = await openReadme();
    const store = mockPostFormWithProgress.getMockImplementation();
    let finish = () => {};
    mockPostFormWithProgress.mockImplementation(async () => {
      await new Promise<void>((resolve) => {
        finish = resolve;
      });
      await store?.();
    });
    fireEvent.change(editor, { target: { value: "DRAFT" } });
    await pickReadme();
    await waitFor(() => expect(mockPostFormWithProgress).toHaveBeenCalled());
    open();
    await waitFor(() => expect(screen.getAllByRole("dialog")).toHaveLength(1));
    finish();
    // The file is read again.
    await waitFor(() =>
      expect(
        queryClient.getQueryData(["files", "content", CID, SID, "readme.txt"]),
      ).toMatchObject({ content_base64: encodeUtf8Base64("new") }),
    );
    await act(() => new Promise((resolve) => setTimeout(resolve, 5)));
    expect(screen.getAllByRole("dialog")).toHaveLength(1);
    expect(screen.queryByText(t("files.changed.title"))).toBeNull();
  }
  const closeFile = () =>
    fireEvent.click(screen.getByLabelText(t("files.closeViewer")));

  it("closes the file on Discard though it was replaced meanwhile (#5528)", async () => {
    await openDuringUpload(closeFile);
    expect(screen.getByText(t("files.unsaved.title"))).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", { name: t("files.unsaved.discard") }),
    );

    await waitFor(() =>
      expect(document.querySelector(".file-viewer")).toBeNull(),
    );
    expect(screen.queryByText(t("files.changed.title"))).toBeNull();
  });

  it.each<[string, () => unknown]>([
    ["the discard confirm", closeFile],
    [
      "the confirm for leaving the tab",
      () =>
        fireEvent.click(
          screen.getByRole("tab", { name: t("serverDetail.tab.console") }),
        ),
    ],
    ["Rename", () => menuItem("a.zip", "files.contextMenu.rename")],
    ["Delete", () => menuItem("a.zip", "files.contextMenu.delete")],
    [
      "the Delete key's confirm",
      () => {
        fireEvent.click(screen.getByRole("checkbox", { name: "a.zip" }));
        fireEvent.keyDown(document.querySelector(".file-tree") as HTMLElement, {
          key: "Delete",
        });
      },
    ],
    ["New folder", () => menuItem("a.zip", "files.contextMenu.newFolder")],
    ["Move to…", () => menuItem("a.zip", "files.contextMenu.moveTo")],
    [
      "the bulk delete",
      () => {
        fireEvent.click(screen.getByRole("checkbox", { name: "a.zip" }));
        fireEvent.click(
          screen.getByRole("button", { name: t("files.bulk.delete") }),
        );
      },
    ],
    [
      "the bulk move",
      () => {
        fireEvent.click(screen.getByRole("checkbox", { name: "a.zip" }));
        fireEvent.click(
          screen.getByRole("button", { name: t("files.bulk.move") }),
        );
      },
    ],
  ])(
    "asks about the replaced file after a Cancel of %s, in its own words (#5528)",
    async (_name, open) => {
      await openDuringUpload(open);
      fireEvent.click(screen.getByRole("button", { name: t("common.cancel") }));
      const save = screen.getByRole("button", { name: t("files.save") });
      expect(save).toBeDisabled();

      await screen.findByText(t("files.changed.title"));
      expect(screen.getByText(t("files.changed.body"))).toBeInTheDocument();
      expect(screen.getAllByRole("dialog")).toHaveLength(1);
      fireEvent.click(screen.getByRole("button", { name: t("common.cancel") }));
      expect(save).toBeEnabled();
      expect(screen.queryByRole("dialog")).toBeNull();
    },
  );

  it("asks about the draft as its file is pasted, after the next overwrite prompt (#5527)", async () => {
    const { editor } = await openReadme();
    const store = mockPostFormWithProgress.getMockImplementation();
    mockPostFormWithProgress
      .mockImplementationOnce(async () => store?.())
      .mockImplementationOnce(() => new Promise(() => {}));
    fireEvent.change(editor, { target: { value: "DRAFT" } });
    for (const name of ["readme.txt", "a.zip"]) {
      fireEvent.click(screen.getByRole("checkbox", { name }));
    }
    fireEvent.keyDown(document, { key: "c", ctrlKey: true });
    await screen.findByText(t("files.copied"));
    fireEvent.keyDown(document, { key: "v", ctrlKey: true });
    await overwrite();
    await waitFor(() =>
      expect(mockPostFormWithProgress).toHaveBeenCalledTimes(1),
    );

    // The paste's next prompt is not covered by the question.
    await screen.findByText(t("files.overwrite.title"));
    await act(() => new Promise((resolve) => setTimeout(resolve, 5)));
    expect(screen.queryByText(t("files.changed.title"))).toBeNull();
    expect(
      screen.getByRole("button", { name: t("files.save"), hidden: true }),
    ).toBeDisabled();
    await overwrite();

    // The second file is still uploading.
    expect(
      await screen.findByText(t("files.changed.title")),
    ).toBeInTheDocument();
  });

  it("keeps an open question about the draft on screen until its answer when a paste asks (#5627)", async () => {
    const { editor, queryClient } = await openReadme();
    fireEvent.change(editor, { target: { value: "DRAFT" } });
    for (const name of ["readme.txt", "a.zip"]) {
      fireEvent.click(screen.getByRole("checkbox", { name }));
    }
    const store = mockPostFormWithProgress.getMockImplementation();
    let sendFirst = () => {};
    mockPostFormWithProgress
      .mockImplementationOnce(async () => {
        await new Promise<void>((resolve) => {
          sendFirst = resolve;
        });
        await store?.();
      })
      .mockImplementationOnce(() => new Promise(() => {}));
    fireEvent.keyDown(document, { key: "c", ctrlKey: true });
    await screen.findByText(t("files.copied"));
    fireEvent.keyDown(document, { key: "v", ctrlKey: true });
    await overwrite();
    await waitFor(() =>
      expect(mockPostFormWithProgress).toHaveBeenCalledTimes(1),
    );
    act(() => {
      queryClient.setQueryData(["files", "content", CID, SID, "readme.txt"], {
        path: "readme.txt",
        content_base64: encodeUtf8Base64("theirs"),
      });
    });
    await screen.findByText(t("files.changed.title"));

    // The paste reaches a.zip, which exists.
    sendFirst();
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
    expect(screen.getByText(t("files.changed.title"))).toBeInTheDocument();
    expect(screen.queryByText(t("files.overwrite.title"))).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: t("common.cancel") }));
    expect(
      await screen.findByText(t("files.overwrite.body", { name: "a.zip" })),
    ).toBeInTheDocument();
    expect(screen.getAllByRole("dialog")).toHaveLength(1);
  });

  // Start a paste of readme.txt and a.zip, which both exist, and answer for the
  // first. Returns what ends its upload, after which the paste asks about a.zip.
  async function pasteUpToTheNextQuestion() {
    for (const name of ["readme.txt", "a.zip"]) {
      fireEvent.click(screen.getByRole("checkbox", { name }));
    }
    let sendFirst = () => {};
    mockPostFormWithProgress
      .mockImplementationOnce(
        () =>
          new Promise<void>((resolve) => {
            sendFirst = resolve;
          }),
      )
      .mockImplementationOnce(() => new Promise(() => {}));
    fireEvent.keyDown(document, { key: "c", ctrlKey: true });
    await screen.findByText(t("files.copied"));
    fireEvent.keyDown(document, { key: "v", ctrlKey: true });
    await overwrite();
    await waitFor(() =>
      expect(mockPostFormWithProgress).toHaveBeenCalledTimes(1),
    );
    return async () => {
      sendFirst();
      await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
    };
  }

  it.each<[string, () => unknown]>([
    ["Delete", () => menuItem("a.zip", "files.contextMenu.delete")],
    ["Rename", () => menuItem("a.zip", "files.contextMenu.rename")],
    ["New folder", () => menuItem("a.zip", "files.contextMenu.newFolder")],
    [
      "the Version history",
      () => {
        const get = mockApi.get.getMockImplementation();
        mockApi.get.mockImplementation((path: string) =>
          path.includes("/files/history")
            ? Promise.resolve({ path: "readme.txt", versions: [] })
            : get?.(path),
        );
        fireEvent.click(
          screen.getByRole("button", { name: t("files.history") }),
        );
      },
    ],
  ])(
    "holds a paste's question back while %s is open (#5644)",
    async (_name, open) => {
      await openReadme();
      const endFirst = await pasteUpToTheNextQuestion();
      open();
      const dialog = await screen.findByRole("dialog");
      await endFirst();
      expect(screen.getAllByRole("dialog")).toEqual([dialog]);

      fireEvent.keyDown(window, { key: "Escape" });
      expect(
        await screen.findByText(t("files.overwrite.body", { name: "a.zip" })),
      ).toBeInTheDocument();
      expect(screen.getAllByRole("dialog")).toHaveLength(1);
    },
  );

  it("takes no answer from the later clicks of a double-click (#5649)", async () => {
    await openReadme();
    const endFirst = await pasteUpToTheNextQuestion();
    await endFirst();
    await screen.findByText(t("files.overwrite.body", { name: "a.zip" }));

    // The first click was on the dialog in front, which it closed.
    for (const button of [
      screen.getByRole("button", { name: t("files.overwrite.overwrite") }),
      screen.getByRole("button", { name: t("files.overwrite.skip") }),
      screen.getByRole("button", { name: t("common.cancel") }),
      screen.getByTestId("modal-backdrop"),
    ]) {
      fireEvent.click(button, { detail: 2 });
    }
    expect(
      screen.getByText(t("files.overwrite.body", { name: "a.zip" })),
    ).toBeInTheDocument();

    fireEvent.click(
      screen.getByRole("button", { name: t("files.overwrite.overwrite") }),
      { detail: 1 },
    );
    await waitFor(() =>
      expect(mockPostFormWithProgress).toHaveBeenCalledTimes(2),
    );
  });

  it("takes no answer to the draft question from the later clicks of a double-click (#5649)", async () => {
    const { editor, queryClient } = await openReadme("theirs");
    fireEvent.change(editor, { target: { value: "DRAFT" } });
    const stored = mockApi.get.getMockImplementation();
    mockApi.get.mockImplementation((path: string) =>
      path.includes("/files?path=readme.txt")
        ? Promise.resolve({
            path: "readme.txt",
            content_base64: encodeUtf8Base64("theirs"),
          })
        : stored?.(path),
    );
    await act(() =>
      queryClient.invalidateQueries({ queryKey: ["files", "content"] }),
    );
    await screen.findByText(t("files.changed.title"));
    const discard = screen.getByRole("button", {
      name: t("files.unsaved.discard"),
    });

    fireEvent.click(discard, { detail: 2 });
    expect(screen.getByText(t("files.changed.title"))).toBeInTheDocument();
    expect(editor).toHaveValue("DRAFT");

    fireEvent.click(discard, { detail: 1 });
    await waitFor(() =>
      expect(screen.getByLabelText(t("files.editorLabel"))).toHaveValue(
        "theirs",
      ),
    );
  });

  it("keeps a question about the draft that a read made moot while a paste's waits (#5644)", async () => {
    const { editor, queryClient } = await openReadme();
    fireEvent.change(editor, { target: { value: "DRAFT" } });
    const endFirst = await pasteUpToTheNextQuestion();
    const stored = mockApi.get.getMockImplementation();
    const read = (answer: () => Promise<unknown>) =>
      mockApi.get.mockImplementation((path: string) =>
        path.includes("/files?path=readme.txt") ? answer() : stored?.(path),
      );
    read(() => Promise.reject(new ApiError(500, {})));
    await act(() =>
      queryClient.invalidateQueries({ queryKey: ["files", "content"] }),
    );
    await screen.findByText(t("files.unreadUnderDraft.title"));
    let readAgain = () => {};
    const succeeded = new Promise<void>((resolve) => {
      readAgain = resolve;
    });
    read(async () => {
      await succeeded;
      return stored?.("/files?path=readme.txt");
    });
    await endFirst();
    readAgain();
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));

    expect(screen.queryByText(t("files.overwrite.title"))).toBeNull();
    expect(
      screen.getByText(t("files.unreadUnderDraft.title")),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: t("common.cancel") }));
    expect(
      await screen.findByText(t("files.overwrite.body", { name: "a.zip" })),
    ).toBeInTheDocument();
    expect(editor).toHaveValue("DRAFT");
  });

  // Opens the Version history of a drafted readme.txt, and its rollback confirm,
  // while an upload replaces the file.
  async function openRollbackDuringUpload() {
    await openDuringUpload(() => {
      const get = mockApi.get.getMockImplementation();
      mockApi.get.mockImplementation((path: string) =>
        path.includes("/files/history")
          ? Promise.resolve({
              path: "readme.txt",
              versions: [version(VID1)],
            })
          : get?.(path),
      );
      fireEvent.click(screen.getByRole("button", { name: t("files.history") }));
    });
    fireEvent.click(
      await screen.findByRole("button", { name: t("files.history.rollback") }),
    );
    expect(screen.getAllByRole("dialog")).toHaveLength(2);
    expect(screen.queryByText(t("files.changed.title"))).toBeNull();
  }

  // The drawer's head and foot each have a Close.
  const closeHistory = () =>
    fireEvent.click(
      within(
        screen.getByRole("dialog", { name: t("files.history.title") }),
      ).getAllByRole("button", { name: t("files.history.close") })[0],
    );

  it("asks about the replaced file once the Version history is closed (#5555)", async () => {
    await openRollbackDuringUpload();
    fireEvent.click(screen.getByRole("button", { name: t("common.cancel") }));
    expect(screen.queryByText(t("files.changed.title"))).toBeNull();
    closeHistory();

    expect(screen.getByText(t("files.changed.title"))).toBeInTheDocument();
    expect(screen.getAllByRole("dialog")).toHaveLength(1);
  });

  it("does not ask about a draft that a rollback dropped (#5555)", async () => {
    await openRollbackDuringUpload();
    mockApi.post.mockResolvedValue(undefined);
    fireEvent.click(
      screen.getByRole("button", { name: t("files.rollback.confirm") }),
    );
    await screen.findByText(t("files.rolledBack"));
    closeHistory();

    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    const editor = await screen.findByLabelText(t("files.editorLabel"));
    fireEvent.change(editor, { target: { value: "DRAFT 2" } });
    expect(screen.getByRole("button", { name: t("files.save") })).toBeEnabled();
  });

  it.each([500, 413, 404])(
    "asks without claiming a change when the file's re-read answers %i (#5556)",
    async (status) => {
      const { editor } = await openReadme();
      fireEvent.change(editor, { target: { value: "DRAFT" } });
      const get = mockApi.get.getMockImplementation();
      mockApi.get.mockImplementation((path: string) =>
        path.includes("/files?path=") && !path.includes("list=")
          ? Promise.reject(new ApiError(status, {}))
          : get?.(path),
      );
      await pickReadme();

      await screen.findByText(t("files.unreadUnderDraft.title"));
      expect(
        screen.getByText(t("files.unreadUnderDraft.body")),
      ).toBeInTheDocument();
      expect(screen.queryByText(t("files.changed.title"))).toBeNull();
      fireEvent.click(screen.getByRole("button", { name: t("common.cancel") }));
      expect(screen.getByLabelText(t("files.editorLabel"))).toHaveValue(
        "DRAFT",
      );
    },
  );

  it("does not ask about a draft written on the dropped content (#5485)", async () => {
    const { queryClient } = await openReadme();
    const finish = await dropTwo();
    // As the page does when it becomes visible again.
    await act(() => queryClient.invalidateQueries({ queryKey: ["files"] }));
    await waitFor(() =>
      expect(screen.getByLabelText(t("files.editorLabel"))).toHaveValue("new"),
    );
    fireEvent.change(screen.getByLabelText(t("files.editorLabel")), {
      target: { value: "DRAFT" },
    });
    await finish();

    await screen.findByText(t("files.bulk.upload.done", { done: 2 }));
    expect(screen.queryByText(t("files.changed.title"))).toBeNull();
  });

  it("does not ask about a draft of a file first read during an extract that left it alone (#5485)", async () => {
    let finish = () => {};
    routeGet({
      detail: server(),
      list: listing([
        { name: "readme.txt", kind: "file" },
        { name: "a.zip", kind: "file" },
      ]),
      content: { path: "readme.txt", content_base64: encodeUtf8Base64("old") },
    });
    mockDownload.fetchFileBlob.mockResolvedValue(new Blob(["zip"]));
    mockPostFormWithProgress.mockImplementation(
      () =>
        new Promise<void>((resolve) => {
          finish = resolve;
        }),
    );
    renderPage();
    await openFiles();
    await screen.findByRole("checkbox", { name: "a.zip" });
    menuItem("a.zip", "files.contextMenu.extractHere");
    await waitFor(() => expect(mockPostFormWithProgress).toHaveBeenCalled());

    fireEvent.click(screen.getByText(/readme\.txt/));
    fireEvent.change(await screen.findByLabelText(t("files.editorLabel")), {
      target: { value: "DRAFT" },
    });
    await act(async () => finish());

    await screen.findByText(t("files.uploaded"));
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: t("files.save") }),
      ).toBeEnabled(),
    );
    expect(screen.queryByText(t("files.changed.title"))).toBeNull();
  });

  it("keeps the draft in the editor on Cancel when the new content is not text (#5460)", async () => {
    const { editor } = await openReadme("\0binary");
    fireEvent.change(editor, { target: { value: "DRAFT" } });
    await pickReadme();
    await screen.findByText(t("files.changed.title"));
    fireEvent.click(screen.getByRole("button", { name: t("common.cancel") }));

    expect(screen.getByLabelText(t("files.editorLabel"))).toHaveValue("DRAFT");
    mockApi.put.mockResolvedValue(undefined);
    fireEvent.click(screen.getByRole("button", { name: t("files.save") }));
    await waitFor(() =>
      expect(mockApi.put).toHaveBeenCalledWith(
        `${FILES_BASE}?path=readme.txt`,
        {
          body: JSON.stringify({ content_base64: encodeUtf8Base64("DRAFT") }),
        },
      ),
    );
  });

  describe("drag-and-drop overwrite", () => {
    function dataTransfer(files: File[]): DataTransfer {
      return {
        files,
        types: files.length > 0 ? ["Files"] : [],
      } as unknown as DataTransfer;
    }

    it("uploads on overwrite click in drop", async () => {
      routeGet({
        detail: server(),
        list: listing([{ name: "readme.txt", kind: "file" }]),
      });
      mockPostFormWithProgress.mockResolvedValue(undefined);
      renderPage();
      await openFiles();
      await screen.findByText(/readme\.txt/);

      const tree = document.querySelector(".file-tree") as HTMLElement;
      const file = new File(["new content"], "readme.txt");
      fireEvent.drop(tree, { dataTransfer: dataTransfer([file]) });

      await screen.findByText(t("files.overwrite.title"));
      fireEvent.click(
        screen.getByRole("button", { name: t("files.overwrite.overwrite") }),
      );

      await waitFor(() => expect(mockPostFormWithProgress).toHaveBeenCalled());
    });

    it("skips a conflicting file on skip click in drop", async () => {
      routeGet({
        detail: server(),
        list: listing([{ name: "readme.txt", kind: "file" }]),
      });
      mockPostFormWithProgress.mockResolvedValue(undefined);
      renderPage();
      await openFiles();
      await screen.findByText(/readme\.txt/);

      const tree = document.querySelector(".file-tree") as HTMLElement;
      const file = new File(["new content"], "readme.txt");
      fireEvent.drop(tree, { dataTransfer: dataTransfer([file]) });

      await screen.findByText(t("files.overwrite.title"));
      fireEvent.click(
        screen.getByRole("button", { name: t("files.overwrite.skip") }),
      );

      await waitFor(() =>
        expect(
          screen.queryByText(t("files.overwrite.title")),
        ).not.toBeInTheDocument(),
      );
      expect(mockPostFormWithProgress).not.toHaveBeenCalled();
    });

    it("overwrite-all skips remaining dialogs and uploads all files", async () => {
      routeGet({
        detail: server(),
        list: listing([
          { name: "a.txt", kind: "file" },
          { name: "b.txt", kind: "file" },
        ]),
      });
      mockPostFormWithProgress.mockResolvedValue(undefined);
      renderPage();
      await openFiles();
      await screen.findByText(/a\.txt/);

      const tree = document.querySelector(".file-tree") as HTMLElement;
      const fileA = new File(["new a"], "a.txt");
      const fileB = new File(["new b"], "b.txt");
      fireEvent.drop(tree, { dataTransfer: dataTransfer([fileA, fileB]) });

      await screen.findByText(t("files.overwrite.title"));
      fireEvent.click(screen.getByText(t("files.overwrite.applyAll")));
      fireEvent.click(
        screen.getByRole("button", { name: t("files.overwrite.overwrite") }),
      );

      await waitFor(() =>
        expect(mockPostFormWithProgress).toHaveBeenCalledTimes(2),
      );
    });

    it("skip-all skips remaining conflicting files on drop", async () => {
      routeGet({
        detail: server(),
        list: listing([
          { name: "a.txt", kind: "file" },
          { name: "b.txt", kind: "file" },
        ]),
      });
      mockPostFormWithProgress.mockResolvedValue(undefined);
      renderPage();
      await openFiles();
      await screen.findByText(/a\.txt/);

      const tree = document.querySelector(".file-tree") as HTMLElement;
      const fileA = new File(["new a"], "a.txt");
      const fileB = new File(["new b"], "b.txt");
      fireEvent.drop(tree, { dataTransfer: dataTransfer([fileA, fileB]) });

      await screen.findByText(t("files.overwrite.title"));
      fireEvent.click(screen.getByText(t("files.overwrite.applyAll")));
      fireEvent.click(
        screen.getByRole("button", { name: t("files.overwrite.skip") }),
      );

      await waitFor(() =>
        expect(
          screen.queryByText(t("files.overwrite.title")),
        ).not.toBeInTheDocument(),
      );
      expect(mockPostFormWithProgress).not.toHaveBeenCalled();
    });

    it("detects conflicts using the listing snapshot from before the yield", async () => {
      // The overwrite check must use the listing entries captured before the
      // drop's first yield: a re-render after it, from a background refetch
      // say, could clear them and skip the prompt.
      routeGet({
        detail: server(),
        list: listing([{ name: "readme.txt", kind: "file" }]),
      });
      mockPostFormWithProgress.mockResolvedValue(undefined);
      renderPage();
      await openFiles();
      await screen.findByText(/readme\.txt/);

      // The next listing read answers empty, as a background refetch during the
      // yield could.
      mockApi.get.mockImplementation((path: string) => {
        if (path.includes("/files?path=") && path.includes("list=")) {
          return Promise.resolve(listing([]));
        }
        return Promise.resolve(server());
      });

      const tree = document.querySelector(".file-tree") as HTMLElement;
      const file = new File(["new content"], "readme.txt");
      fireEvent.drop(tree, { dataTransfer: dataTransfer([file]) });

      expect(
        await screen.findByText(t("files.overwrite.title")),
      ).toBeInTheDocument();
    });

    it("cancel stops the entire upload on drop", async () => {
      routeGet({
        detail: server(),
        list: listing([
          { name: "a.txt", kind: "file" },
          { name: "b.txt", kind: "file" },
        ]),
      });
      mockPostFormWithProgress.mockResolvedValue(undefined);
      renderPage();
      await openFiles();
      await screen.findByText(/a\.txt/);

      const tree = document.querySelector(".file-tree") as HTMLElement;
      const fileA = new File(["new a"], "a.txt");
      const fileB = new File(["new b"], "b.txt");
      fireEvent.drop(tree, { dataTransfer: dataTransfer([fileA, fileB]) });

      await screen.findByText(t("files.overwrite.title"));
      fireEvent.click(screen.getByRole("button", { name: t("common.cancel") }));

      await waitFor(() =>
        expect(
          screen.queryByText(t("files.overwrite.title")),
        ).not.toBeInTheDocument(),
      );
      expect(mockPostFormWithProgress).not.toHaveBeenCalled();
    });

    // A drop of the folder `name`, which holds one file, and of `files`.
    function folderDrop(name: string, files: File[] = []) {
      const dt = new MockDataTransfer();
      let read = false;
      dt.addFile(new File([], ""), {
        isFile: false,
        isDirectory: true,
        name,
        createReader: () => ({
          readEntries: (cb: (entries: unknown[]) => void) => {
            const entries = read
              ? []
              : [
                  {
                    isFile: true,
                    isDirectory: false,
                    name: "inner.txt",
                    file: (resolve: (f: File) => void) =>
                      resolve(new File(["x"], "inner.txt")),
                  },
                ];
            read = true;
            cb(entries);
          },
        }),
      });
      for (const file of files) {
        dt.addFile(file, { isFile: true, isDirectory: false, name: file.name });
      }
      return dt;
    }
    const dropOnTree = (dataTransfer: MockDataTransfer) =>
      fireEvent.drop(document.querySelector(".file-tree") as HTMLElement, {
        dataTransfer,
      });

    it.each<[string, () => MockDataTransfer, keyof typeof en]>([
      [
        "Cancel at an existing folder",
        () => folderDrop("plugins"),
        "common.cancel",
      ],
      [
        "Skip at an existing folder",
        () => folderDrop("plugins"),
        "files.overwrite.skip",
      ],
      [
        "Cancel at an existing file beside a new folder",
        () => folderDrop("fresh", [new File(["x"], "readme.txt")]),
        "common.cancel",
      ],
    ])("creates no folder on %s (#5464)", async (_name, drop, answer) => {
      routeGet({
        detail: server(),
        list: listing([
          { name: "plugins", kind: "directory" },
          { name: "readme.txt", kind: "file" },
        ]),
      });
      mockApi.post.mockResolvedValue(undefined);
      renderPage();
      await openFiles();
      await screen.findByText(/readme\.txt/);

      dropOnTree(drop());
      await screen.findByText(t("files.overwrite.title"));
      fireEvent.click(screen.getByRole("button", { name: t(answer) }));

      await waitFor(() =>
        expect(screen.queryByText(t("files.overwrite.title"))).toBeNull(),
      );
      await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
      expect(mockApi.post).not.toHaveBeenCalled();
      expect(mockPostFormWithProgress).not.toHaveBeenCalled();
    });

    it("lists a folder the drop created though its first upload is refused (#5464)", async () => {
      let created = false;
      mockApi.get.mockImplementation((path: string) =>
        Promise.resolve(
          path.includes("list=")
            ? listing(created ? [{ name: "fresh", kind: "directory" }] : [])
            : server(),
        ),
      );
      mockApi.post.mockImplementation(async () => {
        created = true;
      });
      mockPostFormWithProgress.mockRejectedValue(new ApiError(500, {}));
      renderPage();
      await openFiles();
      await screen.findByText(t("files.empty"));

      dropOnTree(folderDrop("fresh"));

      expect(await screen.findByText(/fresh/)).toBeInTheDocument();
    });

    it("skips folder files when user clicks skip on folder overwrite", async () => {
      routeGet({
        detail: server(),
        list: listing([{ name: "myfolder", kind: "directory" }]),
      });
      mockApi.post.mockResolvedValue(undefined);
      mockPostFormWithProgress.mockResolvedValue(undefined);
      renderPage();
      await openFiles();
      await screen.findByText(/myfolder/);

      const tree = document.querySelector(".file-tree") as HTMLElement;
      const innerFile = new File(["hello"], "readme.txt");
      const folderDt = new MockDataTransfer();
      folderDt.addFile(new File([], ""), {
        isFile: false,
        isDirectory: true,
        name: "myfolder",
        createReader: () => {
          let read = false;
          return {
            readEntries: (cb: (entries: unknown[]) => void) => {
              if (!read) {
                read = true;
                cb([
                  {
                    isFile: true,
                    isDirectory: false,
                    name: "readme.txt",
                    file: (resolve: (f: File) => void) => resolve(innerFile),
                  },
                ]);
              } else {
                cb([]);
              }
            },
          };
        },
      });

      fireEvent.drop(tree, { dataTransfer: folderDt });

      await screen.findByText(t("files.overwrite.title"));
      fireEvent.click(
        screen.getByRole("button", { name: t("files.overwrite.skip") }),
      );

      await waitFor(() =>
        expect(
          screen.queryByText(t("files.overwrite.title")),
        ).not.toBeInTheDocument(),
      );
      expect(mockPostFormWithProgress).not.toHaveBeenCalled();
    });

    it("uploads folder files when user clicks overwrite on folder overwrite", async () => {
      routeGet({
        detail: server(),
        list: listing([{ name: "myfolder", kind: "directory" }]),
      });
      mockApi.post.mockResolvedValue(undefined);
      mockPostFormWithProgress.mockResolvedValue(undefined);
      renderPage();
      await openFiles();
      await screen.findByText(/myfolder/);

      const tree = document.querySelector(".file-tree") as HTMLElement;
      const innerFile = new File(["hello"], "readme.txt");
      const folderDt = new MockDataTransfer();
      folderDt.addFile(new File([], ""), {
        isFile: false,
        isDirectory: true,
        name: "myfolder",
        createReader: () => {
          let read = false;
          return {
            readEntries: (cb: (entries: unknown[]) => void) => {
              if (!read) {
                read = true;
                cb([
                  {
                    isFile: true,
                    isDirectory: false,
                    name: "readme.txt",
                    file: (resolve: (f: File) => void) => resolve(innerFile),
                  },
                ]);
              } else {
                cb([]);
              }
            },
          };
        },
      });

      fireEvent.drop(tree, { dataTransfer: folderDt });

      await screen.findByText(t("files.overwrite.title"));
      fireEvent.click(
        screen.getByRole("button", { name: t("files.overwrite.overwrite") }),
      );

      await waitFor(() => expect(mockPostFormWithProgress).toHaveBeenCalled());
    });
  });
});

describe("Copy/paste", () => {
  it("Ctrl+C copies selected files", async () => {
    routeGet({
      detail: server(),
      list: listing([{ name: "readme.txt", kind: "file" }]),
    });
    renderPage();
    await openFiles();
    await screen.findByText(/readme\.txt/);

    fireEvent.click(screen.getByRole("checkbox", { name: "readme.txt" }));

    fireEvent.keyDown(document, { key: "c", ctrlKey: true });

    expect(await screen.findByText(t("files.copied"))).toBeInTheDocument();
  });

  it("Ctrl+V pastes copied files (download + upload)", async () => {
    routeGet({
      detail: server(),
      list: listing([{ name: "readme.txt", kind: "file" }]),
    });
    mockPostFormWithProgress.mockResolvedValue(undefined);
    renderPage();
    await openFiles();
    await screen.findByText(/readme\.txt/);

    fireEvent.click(screen.getByRole("checkbox", { name: "readme.txt" }));
    fireEvent.keyDown(document, { key: "c", ctrlKey: true });
    await screen.findByText(t("files.copied"));

    fireEvent.keyDown(document, { key: "v", ctrlKey: true });

    await screen.findByText(t("files.overwrite.title"));
    fireEvent.click(
      screen.getByRole("button", { name: t("files.overwrite.overwrite") }),
    );

    await waitFor(() =>
      expect(mockDownload.fetchFileBlob).toHaveBeenCalledWith(
        `${FILES_BASE}/download?path=readme.txt`,
      ),
    );
    await waitFor(() => expect(mockPostFormWithProgress).toHaveBeenCalled());
    const [url] = mockPostFormWithProgress.mock.calls[0];
    expect(url).toBe(`${FILES_BASE}/upload?path=&extract=false`);
  });

  it("paste via context menu triggers download + upload", async () => {
    routeGet({
      detail: server(),
      list: listing([{ name: "readme.txt", kind: "file" }]),
    });
    mockPostFormWithProgress.mockResolvedValue(undefined);
    renderPage();
    await openFiles();
    await screen.findByText(/readme\.txt/);

    const row = screen.getByText(/readme\.txt/).closest("li") as HTMLElement;
    fireEvent.contextMenu(row, { clientX: 100, clientY: 200 });
    fireEvent.click(
      screen.getByRole("menuitem", { name: t("files.contextMenu.copy") }),
    );
    await screen.findByText(t("files.copied"));

    const fileList = document.querySelector(".file-list") as HTMLElement;
    fireEvent.contextMenu(fileList, { clientX: 50, clientY: 50 });
    fireEvent.click(
      screen.getByRole("menuitem", { name: t("files.contextMenu.paste") }),
    );

    await screen.findByText(t("files.overwrite.title"));
    fireEvent.click(
      screen.getByRole("button", { name: t("files.overwrite.overwrite") }),
    );

    await waitFor(() =>
      expect(mockDownload.fetchFileBlob).toHaveBeenCalledWith(
        `${FILES_BASE}/download?path=readme.txt`,
      ),
    );
    await waitFor(() => expect(mockPostFormWithProgress).toHaveBeenCalled());
  });

  it("paste skips file when user clicks skip in overwrite dialog", async () => {
    routeGet({
      detail: server(),
      list: listing([{ name: "readme.txt", kind: "file" }]),
    });
    renderPage();
    await openFiles();
    await screen.findByText(/readme\.txt/);

    fireEvent.click(screen.getByRole("checkbox", { name: "readme.txt" }));
    fireEvent.keyDown(document, { key: "c", ctrlKey: true });
    await screen.findByText(t("files.copied"));

    fireEvent.keyDown(document, { key: "v", ctrlKey: true });
    await screen.findByText(t("files.overwrite.title"));
    fireEvent.click(
      screen.getByRole("button", { name: t("files.overwrite.skip") }),
    );

    await waitFor(() =>
      expect(
        screen.queryByText(t("files.overwrite.title")),
      ).not.toBeInTheDocument(),
    );
    expect(mockDownload.fetchFileBlob).not.toHaveBeenCalled();
  });

  it("Ctrl+C filters out folders from selection", async () => {
    routeGet({
      detail: server(),
      list: listing([
        { name: "world", kind: "directory" },
        { name: "readme.txt", kind: "file" },
      ]),
    });
    mockPostFormWithProgress.mockResolvedValue(undefined);
    renderPage();
    await openFiles();
    await screen.findByText(/readme\.txt/);

    fireEvent.keyDown(document, { key: "a", ctrlKey: true });
    await waitFor(() => {
      expect(screen.getByRole("checkbox", { name: "world" })).toBeChecked();
      expect(
        screen.getByRole("checkbox", { name: "readme.txt" }),
      ).toBeChecked();
    });

    // Copies only the file, not the folder.
    fireEvent.keyDown(document, { key: "c", ctrlKey: true });
    await screen.findByText(t("files.copied"));

    fireEvent.keyDown(document, { key: "v", ctrlKey: true });

    await screen.findByText(t("files.overwrite.title"));
    fireEvent.click(
      screen.getByRole("button", { name: t("files.overwrite.overwrite") }),
    );

    await waitFor(() =>
      expect(mockDownload.fetchFileBlob).toHaveBeenCalledWith(
        `${FILES_BASE}/download?path=readme.txt`,
      ),
    );
    expect(mockDownload.fetchFileBlob).toHaveBeenCalledTimes(1);
  });
});

describe("Moving to the server's top-level folder (#5462)", () => {
  it.each<[string, () => void]>([
    [
      "Move to…",
      () => {
        fireEvent.contextMenu(
          screen
            .getByRole("checkbox", { name: "a.txt" })
            .closest("li") as HTMLElement,
        );
        fireEvent.click(
          screen.getByRole("menuitem", { name: t("files.contextMenu.moveTo") }),
        );
      },
    ],
    [
      "Move selected",
      () => {
        fireEvent.click(screen.getByRole("checkbox", { name: "a.txt" }));
        fireEvent.click(
          screen.getByRole("button", { name: t("files.bulk.move") }),
        );
      },
    ],
  ])("takes / as the destination in %s, and says so", async (_name, open) => {
    routeGet({
      detail: server(),
      list: listing([{ name: "a.txt", kind: "file" }]),
    });
    mockApi.post.mockResolvedValue(undefined);
    renderPage(`/communities/${CID}/servers/${SID}?dir=sub#files`);
    await screen.findByRole("checkbox", { name: "a.txt" });
    open();

    const input = screen.getByLabelText(t("files.bulk.move.destLabel"));
    expect(input).toHaveAccessibleDescription(t("files.bulk.move.destHint"));
    fireEvent.change(input, { target: { value: "/" } });
    fireEvent.click(
      screen.getByRole("button", { name: t("files.bulk.move.confirm") }),
    );

    await waitFor(() =>
      expect(mockApi.post).toHaveBeenCalledWith(`${FILES_BASE}/rename`, {
        body: JSON.stringify({ from: "sub/a.txt", to: "a.txt" }),
      }),
    );
  });
});

describe("Move to... context menu", () => {
  it("opens a dialog and moves the file to the destination", async () => {
    routeGet({
      detail: server(),
      list: listing([{ name: "readme.txt", kind: "file" }]),
    });
    mockApi.post.mockResolvedValue(undefined);
    renderPage();
    await openFiles();

    const row = (await screen.findByText(/readme\.txt/)).closest(
      "li",
    ) as HTMLElement;
    fireEvent.contextMenu(row, { clientX: 100, clientY: 200 });
    fireEvent.click(
      screen.getByRole("menuitem", { name: t("files.contextMenu.moveTo") }),
    );

    const input = screen.getByLabelText(t("files.bulk.move.destLabel"));
    fireEvent.change(input, { target: { value: "archive" } });
    fireEvent.click(
      screen.getByRole("button", { name: t("files.bulk.move.confirm") }),
    );

    await waitFor(() => expect(mockApi.post).toHaveBeenCalled());
    const [url, init] = mockApi.post.mock.calls[0];
    expect(url).toBe(`${FILES_BASE}/rename`);
    expect(JSON.parse((init as { body: string }).body)).toEqual({
      from: "readme.txt",
      to: "archive/readme.txt",
    });
    expect(
      screen.queryByLabelText(t("files.bulk.move.destLabel")),
    ).not.toBeInTheDocument();
  });
});

describe("Arrow key navigation", () => {
  it("moves between rows and clamps focus at each boundary", async () => {
    routeGet({
      detail: server(),
      list: listing([
        { name: "a.txt", kind: "file" },
        { name: "b.txt", kind: "file" },
      ]),
    });
    renderPage();
    await openFiles();
    await screen.findByText(/a\.txt/);

    const buttons = document.querySelectorAll(".file-list .file-name");
    fireEvent.keyDown(document, { key: "ArrowDown" });
    expect(document.activeElement).toBe(buttons[0]);

    fireEvent.keyDown(document, { key: "ArrowDown" });
    expect(document.activeElement).toBe(buttons[1]);

    fireEvent.keyDown(document, { key: "ArrowDown" });
    expect(document.activeElement).toBe(buttons[1]);

    fireEvent.keyDown(document, { key: "ArrowUp" });
    expect(document.activeElement).toBe(buttons[0]);

    fireEvent.keyDown(document, { key: "ArrowUp" });
    expect(document.activeElement).toBe(buttons[0]);

    (buttons[0] as HTMLElement).blur();
    fireEvent.keyDown(document, { key: "ArrowUp" });
    expect(document.activeElement).toBe(buttons[1]);
  });

  it("steps over a symlink or special row, wherever it sits (#3359)", async () => {
    routeGet({
      detail: server(),
      list: listing([
        { name: "first-link", kind: "symlink" },
        { name: "a.txt", kind: "file" },
        { name: "pipe", kind: "other" },
        { name: "b.txt", kind: "file" },
        { name: "last-link", kind: "symlink" },
      ]),
    });
    renderPage();
    await openFiles();
    await screen.findByText(/a\.txt/);

    const a = screen.getByText(/a\.txt/).closest("button");
    const b = screen.getByText(/b\.txt/).closest("button");

    // Entering from the top skips the leading special row.
    fireEvent.keyDown(document, { key: "ArrowDown" });
    expect(document.activeElement).toBe(a);
    // file, special, file: the special row is stepped over, not a dead end.
    fireEvent.keyDown(document, { key: "ArrowDown" });
    expect(document.activeElement).toBe(b);
    // The trailing special row is not a stop either: focus stays on b.txt.
    fireEvent.keyDown(document, { key: "ArrowDown" });
    expect(document.activeElement).toBe(b);
    fireEvent.keyDown(document, { key: "ArrowUp" });
    expect(document.activeElement).toBe(a);
    fireEvent.keyDown(document, { key: "ArrowUp" });
    expect(document.activeElement).toBe(a);

    // Entering from the bottom skips the trailing special row.
    (a as HTMLElement).blur();
    fireEvent.keyDown(document, { key: "ArrowUp" });
    expect(document.activeElement).toBe(b);
  });
});

describe("ServerFilesTab symlink and special entries", () => {
  const mixed = () =>
    listing([
      { name: "a.txt", kind: "file" },
      { name: "link", kind: "symlink" },
      { name: "pipe", kind: "other" },
      { name: "b.txt", kind: "file" },
    ]);

  it("gives them no checkbox and leaves them out of every select-all", async () => {
    routeGet({ detail: server(), list: mixed() });
    renderPage();
    await openFiles();
    await screen.findByText(/a\.txt/);

    expect(screen.queryByRole("checkbox", { name: "link" })).toBeNull();
    expect(screen.queryByRole("checkbox", { name: "pipe" })).toBeNull();

    // A shift-range across them selects only the files.
    fireEvent.click(screen.getByRole("checkbox", { name: "a.txt" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "b.txt" }), {
      shiftKey: true,
    });
    expect(
      await screen.findByText(t("files.selectedCount", { count: 2 })),
    ).toBeInTheDocument();
    fireEvent.keyDown(document, { key: "Escape" });

    // Ctrl+A selects the two files, and the toolbar then counts all selected.
    fireEvent.keyDown(document, { key: "a", ctrlKey: true });
    expect(
      await screen.findByText(t("files.selectedCount", { count: 2 })),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: t("files.deselectAll") }),
    ).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", { name: t("files.deselectAll") }),
    );

    // The toolbar's Select all does the same.
    fireEvent.click(screen.getByRole("button", { name: t("files.selectAll") }));
    expect(
      await screen.findByText(t("files.selectedCount", { count: 2 })),
    ).toBeInTheDocument();
  });

  it("copies and bulk-downloads only the files of a mixed selection", async () => {
    routeGet({ detail: server(), list: mixed() });
    mockDownload.fetchFileBlob.mockResolvedValue(new Blob(["x"]));
    renderPage();
    await openFiles();
    await screen.findByText(/a\.txt/);

    fireEvent.keyDown(document, { key: "a", ctrlKey: true });
    await screen.findByText(t("files.selectedCount", { count: 2 }));

    fireEvent.click(
      screen.getByRole("button", { name: t("files.bulk.download") }),
    );
    await screen.findByText(t("files.bulk.download.done", { done: 2 }));
    const fetched = mockDownload.fetchFileBlob.mock.calls.map(([p]) => p);
    expect(fetched.sort()).toEqual([
      `${FILES_BASE}/download?path=a.txt`,
      `${FILES_BASE}/download?path=b.txt`,
    ]);

    // Ctrl+C then Ctrl+V downloads (to re-upload) the same two files only.
    mockDownload.fetchFileBlob.mockClear();
    fireEvent.keyDown(document, { key: "c", ctrlKey: true });
    await screen.findByText(t("files.copied"));
    fireEvent.keyDown(document, { key: "v", ctrlKey: true });
    // Both pasted names exist already: confirm each overwrite prompt.
    for (const expected of [1, 2]) {
      fireEvent.click(
        await screen.findByRole("button", {
          name: t("files.overwrite.overwrite"),
        }),
      );
      await waitFor(() =>
        expect(mockDownload.fetchFileBlob).toHaveBeenCalledTimes(expected),
      );
    }
    expect(
      mockDownload.fetchFileBlob.mock.calls.map(([p]) => p).sort(),
    ).toEqual([
      `${FILES_BASE}/download?path=a.txt`,
      `${FILES_BASE}/download?path=b.txt`,
    ]);
  });

  it("offers nothing to select or act on in a listing of special entries only", async () => {
    routeGet({
      detail: server(),
      list: listing([
        { name: "link", kind: "symlink" },
        { name: "pipe", kind: "other" },
      ]),
    });
    renderPage();
    await openFiles();
    await screen.findByText(/pipe/);

    expect(screen.queryByRole("checkbox")).toBeNull();
    expect(
      screen.queryByRole("button", { name: t("files.selectAll") }),
    ).toBeNull();
    fireEvent.keyDown(document, { key: "a", ctrlKey: true });
    fireEvent.keyDown(document, { key: "c", ctrlKey: true });
    expect(
      screen.queryByRole("button", { name: t("files.bulk.download") }),
    ).toBeNull();
    expect(screen.queryByText(t("files.copied"))).toBeNull();
    expect(mockDownload.fetchFileBlob).not.toHaveBeenCalled();
    expect(mockDownload.downloadFile).not.toHaveBeenCalled();
  });
});

describe("ServerFilesTab directory downloads (minted grant, #2354)", () => {
  const GRANT_PATH = `${FILES_BASE}/download-grant?path=world`;
  const GRANT_URL = `${FILES_BASE}/download?path=world&grant=jwt-1`;
  const clicks: HTMLAnchorElement[] = [];
  let fetchSpy: MockInstance<typeof fetch>;

  /** URLs the tab requested itself, rather than handing to the browser. */
  const fetchedUrls = () => fetchSpy.mock.calls.map(([input]) => String(input));

  beforeEach(() => {
    clicks.length = 0;
    // Capture the synthesised anchor click instead of navigating.
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (
      this: HTMLAnchorElement,
    ) {
      clicks.push(this);
    });
    fetchSpy = vi.spyOn(globalThis, "fetch");
    mockApi.post.mockResolvedValue({
      download_url: GRANT_URL,
      expires_at: "2026-07-27T04:00:30Z",
    });
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  function downloadDirFromContextMenu() {
    const row = screen.getByText(/world/).closest("li") as HTMLElement;
    fireEvent.contextMenu(row, { clientX: 100, clientY: 200 });
    fireEvent.click(
      screen.getByRole("menuitem", {
        name: t("files.contextMenu.downloadZip"),
      }),
    );
  }

  it("mints a grant for a row download and saves it as {name}.zip", async () => {
    routeGet({
      detail: server(),
      list: listing([{ name: "world", kind: "directory" }]),
    });
    renderPage();
    await openFiles();
    await screen.findByText(/world/);

    downloadDirFromContextMenu();

    await waitFor(() => expect(mockApi.post).toHaveBeenCalledWith(GRANT_PATH));
    await waitFor(() => expect(clicks).toHaveLength(1));
    expect(clicks[0].getAttribute("href")).toBe(GRANT_URL);
    // The API streams the directory as a ZIP, so the saved file is `world.zip`.
    expect(clicks[0].download).toBe("world.zip");
    // The zip is never buffered into the tab: only the browser fetches the
    // grant URL.
    expect(mockDownload.downloadFile).not.toHaveBeenCalled();
    expect(fetchedUrls().filter((url) => url.includes("grant="))).toEqual([]);
  });

  it("mints a grant for a single selected directory in a bulk download", async () => {
    routeGet({
      detail: server(),
      list: listing([
        { name: "world", kind: "directory" },
        { name: "a.txt", kind: "file" },
      ]),
    });
    renderPage();
    await openFiles();
    await screen.findByText(/world/);

    fireEvent.click(screen.getByRole("checkbox", { name: "world" }));
    fireEvent.click(
      screen.getByRole("button", { name: t("files.bulk.download") }),
    );

    await waitFor(() => expect(mockApi.post).toHaveBeenCalledWith(GRANT_PATH));
    await waitFor(() => expect(clicks).toHaveLength(1));
    expect(clicks[0].getAttribute("href")).toBe(GRANT_URL);
    expect(clicks[0].download).toBe("world.zip");
    expect(mockDownload.downloadFile).not.toHaveBeenCalled();
    expect(mockDownload.fetchFileBlob).not.toHaveBeenCalled();
  });

  it("keeps a row file download on the capped fetch, minting nothing", async () => {
    routeGet({
      detail: server(),
      list: listing([{ name: "log.txt", kind: "file" }]),
    });
    renderPage();
    await openFiles();
    await screen.findByText(/log\.txt/);

    const row = screen.getByText(/log\.txt/).closest("li") as HTMLElement;
    fireEvent.contextMenu(row, { clientX: 100, clientY: 200 });
    fireEvent.click(
      screen.getByRole("menuitem", { name: t("files.contextMenu.download") }),
    );

    await waitFor(() =>
      expect(mockDownload.downloadFile).toHaveBeenCalledWith(
        `${FILES_BASE}/download?path=log.txt`,
        "log.txt",
        expect.any(AbortSignal),
      ),
    );
    expect(mockApi.post).not.toHaveBeenCalled();
    expect(clicks).toHaveLength(0);
  });

  it("still rejects an oversize file up front with the too-large toast", async () => {
    const size = 600 * 1024 * 1024;
    routeGet({
      detail: server(),
      list: listing([{ name: "big.bin", kind: "file", size }]),
    });
    mockDownload.downloadFile.mockRejectedValue(
      new DownloadTooLargeError(size),
    );
    renderPage();
    await openFiles();
    await screen.findByText(/big\.bin/);

    const row = screen.getByText(/big\.bin/).closest("li") as HTMLElement;
    fireEvent.contextMenu(row, { clientX: 100, clientY: 200 });
    fireEvent.click(
      screen.getByRole("menuitem", { name: t("files.contextMenu.download") }),
    );

    expect(
      await screen.findByText(
        t("files.error.downloadTooLarge", { size: humanizeBytes(size) }),
      ),
    ).toBeInTheDocument();
    expect(clicks).toHaveLength(0);
  });

  it("shows the must-be-stopped toast when the mint 409s, and saves nothing", async () => {
    routeGet({
      detail: server(),
      list: listing([{ name: "world", kind: "directory" }]),
    });
    mockApi.post.mockRejectedValue(
      new ApiError(409, { reason: "server_unsettled" }),
    );
    renderPage();
    await openFiles();
    await screen.findByText(/world/);

    downloadDirFromContextMenu();

    expect(
      await screen.findByText(t("files.error.notStopped")),
    ).toBeInTheDocument();
    expect(clicks).toHaveLength(0);
  });

  it("routes a mint 403 through the permission glue, and saves nothing", async () => {
    routeGet({
      detail: server(),
      list: listing([{ name: "world", kind: "directory" }]),
    });
    mockApi.post.mockRejectedValue(
      new ApiError(403, { reason: "forbidden", permission: "file:read" }),
    );
    renderPage();
    await openFiles();
    await screen.findByText(/world/);

    downloadDirFromContextMenu();

    expect(
      await screen.findByText(
        t("permissions.deniedNamed", { permission: "file:read" }),
      ),
    ).toBeInTheDocument();
    expect(clicks).toHaveLength(0);
  });
});

describe("ServerFilesTab when the server's state changes (#5461)", () => {
  // The API serves the stored copy at rest and the Worker's live one while the
  // server runs, and the stop's final snapshot replaces the stored copy before
  // the release.
  it.each([
    {
      change: "a start",
      from: {},
      frames: [
        { desired_state: "running", assigned_worker_id: "worker-a" },
        { state: "starting" },
        { state: "running" },
      ],
    },
    {
      change: "a stop",
      from: {
        desired_state: "running",
        observed_state: "running",
        assigned_worker_id: "worker-a",
      },
      frames: [
        { desired_state: "stopped" },
        { state: "stopping" },
        { state: "stopped", assigned_worker_id: null },
      ],
    },
    {
      change: "a crashed server's intent turns to stopped",
      from: { desired_state: "running", observed_state: "crashed" },
      frames: [{ desired_state: "stopped" }],
    },
    {
      change: "the release after a stop",
      from: {
        desired_state: "running",
        observed_state: "running",
        assigned_worker_id: "worker-a",
      },
      frames: [
        { desired_state: "stopped" },
        { state: "stopped" },
        { assigned_worker_id: null },
      ],
    },
  ])(
    "reads the listing and the open file again after $change",
    async ({ from, frames }) => {
      let after = false;
      mockApi.get.mockImplementation((path: string) => {
        if (!path.includes("/files?path="))
          return Promise.resolve(server(from));
        if (path.includes("list=")) {
          return Promise.resolve(
            listing([
              { name: "a.txt", kind: "file" },
              ...(after ? [{ name: "world", kind: "directory" as const }] : []),
            ]),
          );
        }
        return Promise.resolve({
          path: "a.txt",
          content_base64: encodeUtf8Base64(after ? "new" : "old"),
        });
      });
      renderPage();
      await openFiles();
      fireEvent.click(await screen.findByText(/a\.txt/));
      const editor = await screen.findByLabelText(t("files.editorLabel"));
      expect(editor).toHaveValue("old");

      after = true;
      act(() => MockWebSocket.last().open());
      for (const payload of frames) {
        act(() =>
          MockWebSocket.last().message(
            JSON.stringify({ stream: "status", ts: "t", payload }),
          ),
        );
      }

      await waitFor(() => expect(editor).toHaveValue("new"));
      expect(await screen.findByText(/world/)).toBeInTheDocument();
    },
  );

  // Open a.txt on a running server. The API answers a read as `ReadFile` does,
  // and counts the reads it refuses.
  async function openOnRunningServer() {
    const api = {
      state: "running",
      desired_state: "running",
      assigned_worker_id: "worker-a" as string | null,
      stored: "before the run",
      live: "live",
      reads: 0,
      refused: 0,
    };
    mockApi.get.mockImplementation((path: string) => {
      if (!path.includes("/files?path=")) {
        return Promise.resolve(
          server({
            desired_state: "running",
            observed_state: "running",
            assigned_worker_id: "worker-a",
          }),
        );
      }
      const running =
        api.desired_state === "running" &&
        api.state === "running" &&
        api.assigned_worker_id !== null;
      const atRest =
        api.desired_state === "stopped" &&
        ["stopped", "unknown", "crashed"].includes(api.state);
      api.reads++;
      if (!running && !atRest) {
        api.refused++;
        return Promise.reject(
          new ApiError(409, { reason: "server_unsettled" }),
        );
      }
      return Promise.resolve(
        path.includes("list=")
          ? listing([{ name: "a.txt", kind: "file" }])
          : {
              path: "a.txt",
              content_base64: encodeUtf8Base64(running ? api.live : api.stored),
            },
      );
    });
    renderPage();
    await openFiles();
    fireEvent.click(await screen.findByText(/a\.txt/));
    const editor = await screen.findByLabelText(t("files.editorLabel"));
    expect(editor).toHaveValue("live");
    act(() => MockWebSocket.last().open());
    api.reads = 0;
    // One frame, and the render and the reads it starts.
    const send = (payload: Partial<typeof api>) =>
      act(async () => {
        Object.assign(api, payload);
        MockWebSocket.last().message(
          JSON.stringify({ stream: "status", ts: "t", payload }),
        );
        await new Promise((resolve) => setTimeout(resolve, 5));
      });
    return { api, editor, send };
  }

  it("keeps the live text while a stop holds the server, and reads at the release", async () => {
    const { api, editor, send } = await openOnRunningServer();

    await send({ desired_state: "stopped" });
    await send({ state: "stopping" });
    await send({ state: "stopped" });
    expect(api.reads).toBe(0);
    expect(editor).toHaveValue("live");

    api.stored = "after the run";
    await send({ assigned_worker_id: null });
    await waitFor(() => expect(editor).toHaveValue("after the run"));
  });

  it("sends no read that the API would refuse, and reads once it runs again", async () => {
    const { api, editor, send } = await openOnRunningServer();

    for (const state of [
      "crashed",
      "unknown",
      "stopped",
      "starting",
      "restarting",
    ]) {
      await send({ state });
    }
    expect(api.refused).toBe(0);

    api.live = "live again";
    await send({ state: "running" });
    await waitFor(() => expect(editor).toHaveValue("live again"));
    expect(api.refused).toBe(0);
  });
});

describe("ServerFilesTab reads while a stop holds the server (#5482)", () => {
  const RUNNING = {
    desired_state: "running",
    observed_state: "running",
    assigned_worker_id: "worker-a",
  };
  const HELD = { assigned_worker_id: "worker-a" };

  // The page of a server in the state `from`. `content` is what the API answers
  // for each file, once `wait` settles, and `reads` counts the reads of files
  // and folders.
  function renderIn(from: Record<string, unknown>) {
    const api = {
      detail: server(from),
      content: "before",
      reads: 0,
      wait: Promise.resolve(),
    };
    mockApi.get.mockImplementation(async (path: string) => {
      if (!path.includes("/files?path=")) return api.detail;
      api.reads++;
      await api.wait;
      return Promise.resolve(
        path.includes("list=")
          ? listing([
              { name: "a.txt", kind: "file" },
              { name: "b.txt", kind: "file" },
              { name: "sub", kind: "directory" },
            ])
          : { path: "a.txt", content_base64: encodeUtf8Base64(api.content) },
      );
    });
    const { queryClient } = renderPage();
    const enter = (state: Record<string, unknown>) => {
      api.detail = server(state);
      return showDetail(queryClient, api.detail);
    };
    return { api, enter };
  }
  const openRow = async (name: string) =>
    fireEvent.click(await screen.findByRole("button", { name }));
  const editor = () => screen.findByLabelText(t("files.editorLabel"));

  it.each<[string, () => unknown]>([
    ["opening a file", () => openRow("b.txt")],
    ["entering a folder", () => openRow("sub")],
    [
      "opening the tab",
      async () => {
        fireEvent.click(
          screen.getByRole("tab", { name: t("serverDetail.tab.console") }),
        );
        await openFiles();
      },
    ],
  ])("reads nothing on %s, and says when it can", async (_name, action) => {
    const { api, enter } = renderIn(RUNNING);
    await openFiles();
    await screen.findByRole("button", { name: "sub" });
    await enter(HELD);
    api.reads = 0;

    await action();
    expect(await screen.findByText(t("files.heldRead"))).toBeInTheDocument();
    expect(api.reads).toBe(0);
    const close = screen.queryByLabelText(t("files.closeViewer"));

    await enter({});
    // The viewer's head stays through the read.
    expect(screen.queryByLabelText(t("files.closeViewer"))).toBe(close);
    await waitFor(() =>
      expect(screen.queryByText(t("files.heldRead"))).toBeNull(),
    );
    expect(api.reads).toBeGreaterThan(0);
  });

  it("keeps the text read during the run when the window regains focus", async () => {
    const { api, enter } = renderIn(RUNNING);
    await openFiles();
    await openRow("a.txt");
    expect(await editor()).toHaveValue("before");
    await enter(HELD);
    api.reads = 0;

    api.content = "stored before the run";
    await act(async () => {
      focusManager.setFocused(false);
      focusManager.setFocused(true);
      await new Promise((resolve) => setTimeout(resolve, 5));
    });
    focusManager.setFocused(undefined);
    expect(api.reads).toBe(0);
    expect(await editor()).toHaveValue("before");
  });

  it("does not show a file cached before the run", async () => {
    const { enter } = renderIn({});
    await openFiles();
    await openRow("a.txt");
    await editor();
    await openRow("b.txt");
    await editor();
    await enter(RUNNING);
    await enter(HELD);

    await openRow("a.txt");
    expect(await screen.findByText(t("files.heldRead"))).toBeInTheDocument();
    expect(screen.queryByLabelText(t("files.editorLabel"))).toBeNull();
  });

  it("reads the install log at the release, and none during the hold (#5507)", async () => {
    const CRASHED = {
      observed_state: "crashed",
      crash_reason: "forge_install_failed",
    };
    const { api, enter } = renderIn(CRASHED);
    const toggle = async (key: "view" | "hide") =>
      fireEvent.click(
        await screen.findByRole("button", {
          name: t(`serverDetail.installLog.${key}`),
        }),
      );
    // An earlier run's log, then a new run that crashes and is stopped.
    await toggle("view");
    await screen.findByText("before");
    await toggle("hide");
    await enter({ ...CRASHED, ...RUNNING, observed_state: "crashed" });
    await openFiles();
    await enter({ ...CRASHED, ...HELD });
    api.reads = 0;

    await toggle("view");
    expect(screen.queryByText("before")).toBeNull();
    expect(screen.getAllByText(t("files.heldRead"))).not.toHaveLength(0);
    expect(api.reads).toBe(0);

    api.content = "after";
    await enter(CRASHED);
    expect(await screen.findByText("after")).toBeInTheDocument();
  });

  const refocus = () =>
    act(async () => {
      focusManager.setFocused(false);
      focusManager.setFocused(true);
      focusManager.setFocused(undefined);
    });
  type Enter = ReturnType<typeof renderIn>["enter"];

  it.each<[string, Record<string, unknown>, (enter: Enter) => unknown]>([
    ["a stop whose hold was not seen", RUNNING, (enter) => enter({})],
    [
      "a start",
      {},
      async (enter) => {
        await enter({ ...RUNNING, observed_state: "starting" });
        await enter(RUNNING);
      },
    ],
    [
      "a failed rollback that landed",
      {},
      async () => {
        const get = mockApi.get.getMockImplementation();
        mockApi.get.mockImplementation((path: string) =>
          path.includes("/files/history")
            ? Promise.resolve({ path: "a.txt", versions: [version(VID1)] })
            : get?.(path),
        );
        mockApi.post.mockRejectedValue(
          new ApiError(503, { reason: "storage_unavailable" }),
        );
        fireEvent.click(
          screen.getByRole("button", { name: t("files.history") }),
        );
        fireEvent.click(
          await screen.findByRole("button", {
            name: t("files.history.rollback"),
          }),
        );
        fireEvent.click(
          screen.getByRole("button", { name: t("files.rollback.confirm") }),
        );
        await screen.findByText(t("files.error.storageMayHaveApplied"));
        fireEvent.click(
          screen.getAllByRole("button", {
            name: t("files.history.close"),
          })[0],
        );
      },
    ],
    ["a focus refetch", {}, refocus],
  ])(
    "judges a draft by the read after %s, and holds Save for it (#5572)",
    async (_name, from, cause) => {
      const { api, enter } = renderIn(from);
      await openFiles();
      await openRow("a.txt");
      fireEvent.change(await editor(), { target: { value: "DRAFT" } });
      const save = screen.getByRole("button", { name: t("files.save") });
      expect(save).toBeEnabled();

      let answer = () => {};
      api.content = "after";
      api.wait = new Promise((resolve) => {
        answer = resolve;
      });
      await cause(enter);
      await waitFor(() => expect(save).toBeDisabled());
      expect(screen.queryByText(t("files.changed.title"))).toBeNull();

      await act(async () => answer());
      await screen.findByText(t("files.changed.title"));
      expect(save).toBeDisabled();
      fireEvent.click(screen.getByRole("button", { name: t("common.cancel") }));
      expect(save).toBeEnabled();
      expect(await editor()).toHaveValue("DRAFT");
    },
  );

  it("does not judge a draft by the save of another file (#5572)", async () => {
    const { enter } = renderIn({});
    let saved = () => {};
    mockApi.put.mockReturnValue(
      new Promise<void>((resolve) => {
        saved = resolve;
      }),
    );
    await openFiles();
    await openRow("a.txt");
    fireEvent.change(await editor(), { target: { value: "SAVED IN A" } });
    fireEvent.click(screen.getByRole("button", { name: t("files.save") }));
    await openRow("b.txt");
    fireEvent.click(
      await screen.findByRole("button", { name: t("files.unsaved.discard") }),
    );
    await waitFor(async () => expect(await editor()).toHaveValue("before"));
    fireEvent.change(await editor(), { target: { value: "DRAFT OF B" } });

    await act(async () => saved());
    await screen.findByText(t("files.saved"));
    await enter(HELD);
    await enter({});
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
    expect(screen.queryByText(t("files.changed.title"))).toBeNull();
    expect(screen.getByRole("button", { name: t("files.save") })).toBeEnabled();
  });

  it("keeps the draft in the editor after a failed read at the release, and judges it by the next (#5572)", async () => {
    const { api, enter } = renderIn({});
    await openFiles();
    await openRow("a.txt");
    fireEvent.change(await editor(), { target: { value: "DRAFT" } });
    // A start that never came to run: the hold drops the text under the draft.
    await enter({ ...RUNNING, observed_state: "starting" });
    await enter(HELD);
    api.wait = Promise.reject(new ApiError(500, {}));
    api.wait.catch(() => {});
    await enter({});
    await screen.findByText(t("files.unreadUnderDraft.title"));
    fireEvent.click(screen.getByRole("button", { name: t("common.cancel") }));
    expect(await editor()).toHaveValue("DRAFT");
    // A read that fails again asks nothing new.
    await refocus();
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
    expect(screen.queryByRole("dialog")).toBeNull();

    api.content = "after";
    api.wait = Promise.resolve();
    await refocus();
    expect(
      await screen.findByText(t("files.changed.title")),
    ).toBeInTheDocument();
    expect(await editor()).toHaveValue("DRAFT");
  });

  // The query keeps a refusal as its error until the next read settles.
  it.each<[string, ...Record<string, unknown>[]]>([
    ["a start", {}, { ...RUNNING, observed_state: "starting" }, RUNNING],
    ["a stop", RUNNING, { ...HELD, observed_state: "stopping" }, {}],
    ["a start not seen yet", {}, {}, RUNNING],
  ])(
    "asks nothing about a read refused during %s (#5572)",
    async (_name, from, during, after) => {
      const { api, enter } = renderIn(from);
      await openFiles();
      await openRow("a.txt");
      fireEvent.change(await editor(), { target: { value: "DRAFT" } });
      const unread = vi.fn();
      const observer = new MutationObserver(() => {
        if (screen.queryByText(t("files.unreadUnderDraft.title"))) unread();
      });
      observer.observe(document.body, { childList: true, subtree: true });
      await enter(during);
      api.wait = Promise.reject(
        new ApiError(409, { reason: "server_unsettled" }),
      );
      api.wait.catch(() => {});
      await refocus();
      await act(() => new Promise((resolve) => setTimeout(resolve, 20)));

      let answer = () => {};
      api.wait = new Promise((resolve) => {
        answer = resolve;
      });
      await enter(after);
      await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
      await act(async () => answer());
      await waitFor(() =>
        expect(
          screen.getByRole("button", { name: t("files.save") }),
        ).toBeEnabled(),
      );
      observer.disconnect();
      expect(unread).not.toHaveBeenCalled();
      expect(await editor()).toHaveValue("DRAFT");
    },
  );

  it("asks about a failed read again once one succeeded after a Cancel (#5572)", async () => {
    const { api, enter } = renderIn({});
    await openFiles();
    await openRow("a.txt");
    fireEvent.change(await editor(), { target: { value: "DRAFT" } });
    // A start that never came to run: the hold drops the text under the draft.
    const failedRelease = async () => {
      await enter({ ...RUNNING, observed_state: "starting" });
      await enter(HELD);
      api.wait = Promise.reject(new ApiError(500, {}));
      api.wait.catch(() => {});
      await enter({});
      await screen.findByText(t("files.unreadUnderDraft.title"));
    };
    await failedRelease();
    fireEvent.click(screen.getByRole("button", { name: t("common.cancel") }));
    api.wait = Promise.resolve();
    await refocus();
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
    expect(screen.queryByRole("dialog")).toBeNull();

    await failedRelease();
  });

  it("holds Save at the release until the file is read again (#5485)", async () => {
    const { api, enter } = renderIn(RUNNING);
    await openFiles();
    await openRow("a.txt");
    fireEvent.change(await editor(), { target: { value: "DRAFT" } });
    await enter(HELD);

    let answer = () => {};
    api.content = "after";
    api.wait = new Promise((resolve) => {
      answer = resolve;
    });
    await enter({});
    const save = screen.getByRole("button", { name: t("files.save") });
    expect(screen.queryByText(t("common.serverAssigned"))).toBeNull();
    expect(save).toBeDisabled();

    await act(async () => answer());
    await screen.findByText(t("files.changed.title"));
    fireEvent.click(screen.getByRole("button", { name: t("common.cancel") }));
    expect(save).toBeEnabled();
  });

  it("reads an open install log at the release when the page saw no hold (#5525)", async () => {
    const CRASHED = {
      observed_state: "crashed",
      crash_reason: "forge_install_failed",
    };
    const { api, enter } = renderIn({ ...RUNNING, ...CRASHED });
    fireEvent.click(
      await screen.findByRole("button", {
        name: t("serverDetail.installLog.view"),
      }),
    );
    await screen.findByText("before");

    api.content = "after";
    await enter(CRASHED);
    expect(await screen.findByText("after")).toBeInTheDocument();
  });

  it("asks at the release before a draft of older text can be saved", async () => {
    const { api, enter } = renderIn({});
    await openFiles();
    await openRow("a.txt");
    fireEvent.change(await editor(), { target: { value: "DRAFT" } });
    // A start that never came to run: the text under the draft is not live.
    await enter({ ...RUNNING, observed_state: "starting" });
    await enter(HELD);
    expect(screen.queryByLabelText(t("files.editorLabel"))).toBeNull();

    api.content = "after";
    await enter({});
    await screen.findByText(t("files.changed.title"));
    expect(await editor()).toHaveValue("DRAFT");
    fireEvent.click(
      screen.getByRole("button", { name: t("files.unsaved.discard") }),
    );
    await waitFor(async () => expect(await editor()).toHaveValue("after"));
  });
});

// A stop holds its Worker until the final snapshot settles, and the API refuses
// every write to the files until the release (409 server_assigned). The writes
// are held, with the reason, and the downloads stay.
describe("ServerFilesTab a stopped server its Worker still holds", () => {
  const held = { assigned_worker_id: "worker-a" };

  // Show the listing, and a.txt too with `file`, on a running server, then stop
  // it into the hold `srv`: the tab reads neither while held.
  async function openHeldFiles(
    srv: Record<string, unknown> = held,
    file = false,
  ) {
    let detail = server({
      ...held,
      desired_state: "running",
      observed_state: "running",
    });
    mockApi.get.mockImplementation((path: string) => {
      if (path.includes("/files/history")) {
        return Promise.resolve({ path: "a.txt", versions: [version(VID1)] });
      }
      if (path.includes("/files?path=") && !path.includes("list=")) {
        return Promise.resolve({
          path: "a.txt",
          content_base64: encodeUtf8Base64("hi\n"),
        });
      }
      if (path.includes("/files?path=")) {
        return Promise.resolve(listing([{ name: "a.txt", kind: "file" }]));
      }
      return Promise.resolve(detail);
    });
    const { queryClient } = renderPage();
    await openFiles();
    const row = await screen.findByText(/a\.txt/);
    if (file) {
      fireEvent.click(row);
      await screen.findByLabelText(t("files.editorLabel"));
    }
    detail = server(srv);
    await showDetail(queryClient, detail);
  }

  function editOpenFile() {
    fireEvent.change(screen.getByLabelText(t("files.editorLabel")), {
      target: { value: "edited\n" },
    });
    return screen.getByRole("button", { name: t("files.save") });
  }

  function menuItemNames() {
    return within(screen.getByRole("menu"))
      .getAllByRole("menuitem")
      .map((item) => item.textContent);
  }

  it("shows the reason, not the running notice", async () => {
    await openHeldFiles();

    expect(screen.getByText(t("common.serverAssigned"))).toBeInTheDocument();
    expect(
      screen.queryByText(t("files.runningNotice")),
    ).not.toBeInTheDocument();
  });

  it("offers no write in the context menu, but keeps the download", async () => {
    await openHeldFiles();

    fireEvent.contextMenu(screen.getByText(/a\.txt/));
    expect(menuItemNames()).toEqual([
      t("files.contextMenu.open"),
      t("files.contextMenu.download"),
      t("files.contextMenu.copy"),
    ]);
    fireEvent.keyDown(document, { key: "Escape" });

    // Empty space offers only writes (upload, new folder): no menu at all.
    fireEvent.contextMenu(document.querySelector(".file-list") as HTMLElement);
    expect(screen.queryByRole("menu")).toBeNull();
  });

  it("holds the bulk delete and move, but not the bulk download", async () => {
    await openHeldFiles();

    fireEvent.click(screen.getByRole("checkbox", { name: "a.txt" }));
    for (const name of [t("files.bulk.delete"), t("files.bulk.move")]) {
      const button = screen.getByRole("button", { name });
      expect(button).toBeDisabled();
      expect(button).toHaveAttribute("title", t("common.serverAssigned"));
    }
    expect(
      screen.getByRole("button", { name: t("files.bulk.download") }),
    ).toBeEnabled();
  });

  it.each([
    ["Delete", { key: "Delete" }],
    ["F2", { key: "F2" }],
    ["Ctrl+V", { key: "v", ctrlKey: true }],
  ])("ignores %s on a selection", async (_name, init) => {
    await openHeldFiles();

    fireEvent.click(screen.getByRole("checkbox", { name: "a.txt" }));
    // Copy is a read: the clipboard fills, and only the paste is held.
    fireEvent.keyDown(document, { key: "c", ctrlKey: true });
    await screen.findByText(t("files.copied"));
    fireEvent.keyDown(document, init);

    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(mockDownload.fetchFileBlob).not.toHaveBeenCalled();
  });

  it("takes no drop", async () => {
    await openHeldFiles();

    fireEvent.drop(document.querySelector(".file-tree") as HTMLElement, {
      dataTransfer: {
        files: [new File(["new"], "a.txt")],
        types: ["Files"],
      },
    });

    // A drop taken shows its preparing line at once, then yields before it
    // asks to overwrite a.txt.
    expect(
      screen.queryByText(t("files.upload.preparing")),
    ).not.toBeInTheDocument();
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(mockPostFormWithProgress).not.toHaveBeenCalled();
  });

  it("holds the editor's Save with the reason, but not the download", async () => {
    await openHeldFiles(held, true);

    const save = editOpenFile();
    expect(save).toBeDisabled();
    expect(save).toHaveAccessibleDescription(t("common.serverAssigned"));
    expect(
      screen.getByRole("button", { name: t("files.download") }),
    ).toBeEnabled();
  });

  it("holds the rollback confirm with the reason", async () => {
    await openHeldFiles(held, true);

    fireEvent.click(screen.getByRole("button", { name: t("files.history") }));
    await screen.findByText(versionDate(VID1).toLocaleString());
    fireEvent.click(
      screen.getByRole("button", { name: t("files.history.rollback") }),
    );

    const confirm = screen.getByRole("button", {
      name: t("files.rollback.confirm"),
    });
    expect(confirm).toBeDisabled();
    expect(confirm).toHaveAccessibleDescription(t("common.serverAssigned"));
  });

  // A hold the Worker's refusal of the final snapshot keeps names that refusal
  // on every held write.
  it("words every held write's reason by the refusal", async () => {
    await openHeldFiles({ ...held, final_snapshot_refusal: "busy" }, true);
    const reason = t("common.serverHeld.busy");

    expect(
      screen.getByText(reason, { selector: ".notice" }),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("checkbox", { name: "a.txt" }));
    expect(
      screen.getByRole("button", { name: t("files.bulk.delete") }),
    ).toHaveAttribute("title", reason);
    const save = editOpenFile();
    expect(save).toHaveAccessibleDescription(reason);
    fireEvent.click(screen.getByRole("button", { name: t("files.history") }));
    await screen.findByText(versionDate(VID1).toLocaleString());
    fireEvent.click(
      screen.getByRole("button", { name: t("files.history.rollback") }),
    );
    expect(
      screen.getByRole("button", { name: t("files.rollback.confirm") }),
    ).toHaveAccessibleDescription(reason);
    expect(
      screen.queryByText(t("common.serverAssigned")),
    ).not.toBeInTheDocument();
  });

  it("frees the writes on the release frame", async () => {
    await openHeldFiles(held, true);
    const save = editOpenFile();
    expect(save).toBeDisabled();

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

    // The frame alone frees them: every REST read still answers worker-a. The
    // draft typed while held is kept for the save.
    await waitFor(() => expect(save).toBeEnabled());
    expect(
      screen.queryByText(t("common.serverAssigned")),
    ).not.toBeInTheDocument();
    fireEvent.contextMenu(screen.getByRole("button", { name: "a.txt" }));
    expect(menuItemNames()).toContain(t("files.contextMenu.rename"));
  });
});
