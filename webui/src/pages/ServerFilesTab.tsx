/**
 * Files tab — two-pane browser + viewer/editor and basic file operations
 * (WEBUI_SPEC.md 6.6).
 *
 * Left pane: a directory listing (entries + a `truncated` notice when the
 * Worker clipped the live listing) with path breadcrumbs. Right pane: a viewer,
 * which downloads and deletes the open file. A text file opens in an editor
 * whose Save issues a versioned base64 `PUT`; a binary file has no editor or
 * preview. Operations: upload, mkdir, rename, delete
 * (a plain confirm, with nothing to type), download (a file reuses the
 * authenticated helper in api/download.ts; a directory is saved from a minted
 * grant URL — #2354).
 *
 * Permission gating mirrors the API route gates (servers/api/files.py):
 * `file:read` browses/views/downloads/searches, `file:edit` writes/uploads/
 * mkdir/rename/deletes, `file:history` lists versions, `file:rollback` reverts.
 * A 403 routes through onForbidden; other errors use the feature-local toast
 * presentation contract. `content_dir_protected` instead changes the visible
 * notice and remains local control flow.
 *
 * The typed JSON client has no query-param helper, so the file routes' `?path=`
 * / `?list=` / `?extract=` are appended to the interpolated path as a string and
 * cast to the path type at the call site — the same escape hatch the lifecycle
 * controls use for `?force=`.
 *
 * Search (#451) posts a `{query, by, max_results}` body to `files/search` and
 * renders the matched paths as buttons that open the hit in the viewer (and
 * point the browser at its parent directory). The viewer's History drawer reads
 * `files/history` (a bounded version ring — see the retention hint) and rolls a
 * file back via `files/rollback`, refreshing both the content and the list.
 */

import {
  useIsMutating,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import type { StructuredPatchHunk } from "diff";
import { zip } from "fflate";
import {
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import { useNavigate as useRouterNavigate } from "react-router";
import {
  ApiError,
  api,
  isUploadAbortError,
  postFormWithProgress,
} from "../api/client.ts";
import {
  DownloadTooLargeError,
  downloadFile,
  fetchFileBlob,
  isAbortError,
  MAX_DOWNLOAD_BYTES,
  saveUrlAs,
} from "../api/download.ts";
import { MAX_EDIT_BYTES } from "../api/limits.ts";
import { apiPath } from "../api/path.ts";
import type { components } from "../api/schema";
import { isComposing } from "../components/isComposing.ts";
import { getToastZone, Modal, topmostDialog } from "../components/Modal.tsx";
import { clampPopoverOffset, VIEWPORT_MARGIN } from "../components/Popover.tsx";
import { SimpleConfirmDialog } from "../components/SimpleConfirmDialog.tsx";
import { useToast } from "../components/Toast.tsx";
import { UploadProgress } from "../components/UploadProgress.tsx";
import { useUploadProgress } from "../components/useUploadProgress.ts";
import { humanizeBytes, shortId } from "../format.ts";
import { type TranslationKey, t } from "../i18n/index.ts";
import type { Can } from "../permissions/useCan.ts";
import { useOnForbidden } from "../permissions/useOnForbidden.ts";
import { classifyQueryResult } from "../queryState.ts";
import { operationLabel } from "./auditShared.tsx";
import {
  base64ByteLength,
  diffFileContents,
  type FileDiff,
} from "./fileDiff.ts";
import {
  type DecodedText,
  decodeBase64Text,
  encodeTextBase64,
  isProbablyText,
} from "./fileText.ts";
import {
  fileChangeErrorPresentation,
  fileListErrorPresentation,
  fileOperationErrorPresentation,
  fileReadErrorPresentation,
  fileRollbackErrorPresentation,
  fileSaveErrorPresentation,
  fileTooLargePresentation,
  fileVersionReadErrorPresentation,
} from "./serverFilesErrorPresentation.ts";
import {
  atRestWriteRefusal,
  finalSnapshotRefusal,
  normalizeState,
  serverAssignedKey,
} from "./serverState.ts";
import { isModLoader } from "./serverType.ts";
import { useFileBrowserParams } from "./urlState.ts";
import { type NavState, useNavHistory } from "./useNavHistory.ts";

/** Convert a version ID ({ns_timestamp:020d}-{hex8}) to a Date. */
export function versionDate(versionId: string): Date {
  const nsStr = versionId.split("-")[0];
  const ms = Number(BigInt(nsStr) / 1000000n);
  return new Date(ms);
}

type DirListing = components["schemas"]["DirListingResponse"];
type FileContent = components["schemas"]["FileContentResponse"];
type DirEntry = components["schemas"]["DirEntryResponse"];
type ServerResponse = components["schemas"]["ServerResponse"];
type SearchResult = components["schemas"]["SearchResponse"];
type FileVersions = components["schemas"]["FileVersionsResponse"];
type FileVersion = components["schemas"]["FileVersionResponse"];
type FileDownloadGrant = components["schemas"]["FileDownloadGrantResponse"];

/** Only a regular file can be opened and only a directory browsed into. */
function openable(entry: DirEntry): boolean {
  return entry.kind === "file" || entry.kind === "directory";
}

/** True when the error is a 409 content_dir_protected rejection. */
function isContentDirProtected(error: unknown): boolean {
  return (
    error instanceof ApiError &&
    error.status === 409 &&
    error.reason === "content_dir_protected"
  );
}

/** The loader-aware noun for the managed-content tab (Mods vs Plugins). */
function contentTabNoun(serverType: string): string {
  return isModLoader(serverType)
    ? t("serverDetail.tab.mods")
    : t("serverDetail.tab.plugins");
}

/** Base `/communities/{cid}/servers/{sid}/files` path for `server`. */
function filesBase(communityId: string, serverId: string): string {
  return apiPath("/api/communities/{community_id}/servers/{server_id}/files", {
    community_id: communityId,
    server_id: serverId,
  });
}

/** Maximum file upload size (512 MiB). */
const MAX_UPLOAD_BYTES = 512 * 1024 * 1024;

/** The `<input>` types the user types no text into; every other is a text field. */
const NON_TEXT_INPUT_TYPES = new Set([
  "button",
  "checkbox",
  "color",
  "file",
  "hidden",
  "image",
  "radio",
  "range",
  "reset",
  "submit",
]);

/** Join a directory rel-path and a child name into a POSIX rel-path. */
function joinPath(dir: string, name: string): string {
  return dir === "" ? name : `${dir}/${name}`;
}

/**
 * The name a downloaded entry is saved under. The API streams a directory as a
 * ZIP archive, so its saved name carries the `.zip` suffix the bare entry name
 * lacks (issue #2018).
 */
function downloadName(name: string, isDir: boolean): string {
  return isDir ? `${name}.zip` : name;
}

/**
 * Save the directory at `path` as `filename` by minting a self-authenticating
 * URL and handing it to the browser (issue #2354).
 *
 * The API builds a directory's zip incrementally, so the response declares no
 * `Content-Length` and buffering it into a Blob just to attach the Bearer header
 * aborts past {@link MAX_DOWNLOAD_BYTES} — precisely what a multi-GB `world`
 * hit (#2027). A grant lives ~30 s, so minting and clicking are one step: never
 * minted on render, on selection, or cached.
 *
 * Single files deliberately stay on {@link downloadFile}: the API declares their
 * `Content-Length` whenever the size resolves, so an oversize one is rejected
 * before a byte is read and toasts the size. The anchor path has no such
 * pre-flight — it would save the error document under the intended filename.
 */
async function saveDirViaGrant(
  communityId: string,
  serverId: string,
  path: string,
  filename: string,
): Promise<void> {
  const grant = (await api.post(
    `${filesBase(communityId, serverId)}/download-grant?path=${encodeURIComponent(path)}` as never,
  )) as FileDownloadGrant;
  saveUrlAs(grant.download_url, filename);
}

/** The directory portion of a rel-path ("" for a top-level file). */
function parentDir(path: string): string {
  const cut = path.lastIndexOf("/");
  return cut === -1 ? "" : path.slice(0, cut);
}

/** Split a rel-path into ordered breadcrumb segments with their cumulative path. */
function breadcrumbs(path: string): { name: string; path: string }[] {
  if (path === "") {
    return [];
  }
  const parts = path.split("/");
  return parts.map((name, i) => ({
    name,
    path: parts.slice(0, i + 1).join("/"),
  }));
}

/**
 * Hands out the abort signal for a component's next file download
 * (issue #1728). Starting a new download aborts the previous in-flight one,
 * and unmounting the owning component aborts whatever is still running, so a
 * download never outlives its view. Callers swallow the resulting AbortError
 * via {@link isAbortError} — an intentional cancel is not a user-visible
 * failure.
 *
 * Supersede-on-new fits views where a new request means "the same download
 * again" (the Viewer's single file, the Toolbar's single selection). Where
 * concurrent downloads of different files are legitimate, use
 * {@link useDownloadSignals} instead.
 */
function useDownloadSignal(): () => AbortSignal {
  const controller = useRef<AbortController | null>(null);
  useEffect(
    () => () => {
      controller.current?.abort();
    },
    [],
  );
  return useCallback(() => {
    controller.current?.abort();
    controller.current = new AbortController();
    return controller.current.signal;
  }, []);
}

/**
 * Per-download variant of {@link useDownloadSignal}: every call hands out an
 * independent signal, and only unmounting the owning component aborts the
 * ones still in flight. Used by the Listing's row downloads, where starting a
 * second download must not cancel the first (PR #1778 review). Aborting an
 * already-settled controller at unmount is a no-op, so spent entries are
 * harmless.
 */
function useDownloadSignals(): () => AbortSignal {
  const controllers = useRef<AbortController[]>([]);
  useEffect(
    () => () => {
      for (const controller of controllers.current) {
        controller.abort();
      }
    },
    [],
  );
  return useCallback(() => {
    const controller = new AbortController();
    controllers.current.push(controller);
    return controller.signal;
  }, []);
}

/**
 * Recursively read all files from a dropped directory entry.
 *
 * `readEntries()` may not return all entries in a single call (browser-imposed
 * batch limit), so we loop until it returns an empty array.
 */
async function readAllFiles(
  entry: FileSystemDirectoryEntry,
  basePath: string,
): Promise<Array<{ file: File; relativeDirPath: string }>> {
  const results: Array<{ file: File; relativeDirPath: string }> = [];

  const readEntries = (
    reader: FileSystemDirectoryReader,
  ): Promise<FileSystemEntry[]> =>
    new Promise((resolve) => {
      const all: FileSystemEntry[] = [];
      const readBatch = () => {
        reader.readEntries((entries) => {
          if (entries.length === 0) {
            resolve(all);
          } else {
            all.push(...entries);
            readBatch();
          }
        });
      };
      readBatch();
    });

  const entries = await readEntries(entry.createReader());

  for (const child of entries) {
    if (child.isFile) {
      const file = await new Promise<File>((resolve) =>
        (child as FileSystemFileEntry).file(resolve),
      );
      results.push({ file, relativeDirPath: basePath });
    } else if (child.isDirectory) {
      const subResults = await readAllFiles(
        child as FileSystemDirectoryEntry,
        `${basePath}/${child.name}`,
      );
      results.push(...subResults);
    }
  }

  return results;
}

export function ServerFilesTab({
  server,
  communityId,
  can,
  maxBulkDownloadBytes = MAX_DOWNLOAD_BYTES,
}: {
  server: ServerResponse;
  communityId: string;
  can: Can;
  /**
   * Aggregate cap for a multi-file bulk download's running byte total. Injected
   * only by tests so they can trip the guard on a few small blobs instead of
   * allocating half a gigabyte (#2063); production always uses the default.
   */
  maxBulkDownloadBytes?: number;
}) {
  const { showToast } = useToast();
  const onForbidden = useOnForbidden();
  const queryClient = useQueryClient();

  const canRead = can("file:read", { serverId: server.id });
  const canEdit = can("file:edit", { serverId: server.id });
  const writeRefusal = atRestWriteRefusal(
    normalizeState(server.observed_state),
    normalizeState(server.desired_state),
    server.assigned_worker_id !== null,
  );
  const notAtRest = writeRefusal === "not_at_rest";
  // A stop holds its Worker until the final snapshot settles, and the API
  // refuses every write until the release (409 server_assigned, #3998), while
  // it still serves the reads: the writes are held, the downloads stay.
  const held = writeRefusal === "server_assigned";
  // Named by the Worker's refusal of the final snapshot, if any (#4057).
  const heldReason = serverAssignedKey(
    finalSnapshotRefusal(server.final_snapshot_refusal),
  );

  // URL-driven file browser state: `?dir=` and `?file=` query params sync with
  // the browser history so back/forward restore the prior view (#1484).
  const [urlParams, setUrlParams] = useFileBrowserParams();

  // Current directory rel-path ("" is the working-set root) and the open file,
  // tracked through a navigation history stack (issue #1475). The initial state
  // is seeded from the URL so refreshing / deep-linking restores the view.
  const {
    current: nav,
    navigate: navNavigate,
    goBack: navGoBack,
    goForward: navGoForward,
    jumpTo,
    canGoBack,
    canGoForward,
  } = useNavHistory({ dir: urlParams.dir, openFile: urlParams.file });
  const dir = nav.dir;
  const openFile = nav.openFile;

  // Sync between the internal nav stack and URL query params (#1484). All
  // internal navigation goes through the wrapped helpers below, which push the
  // URL synchronously — no effect-based nav→URL sync needed.
  //
  // For browser back/forward, React Router's location changes are detected via
  // a useEffect on `urlParams`, which compares the URL with the view (#4508).
  const navRef = useRef(nav);
  navRef.current = nav;

  const navigate = useCallback(
    (next: NavState) => {
      if (next.dir === dir && next.openFile === openFile) return;
      navNavigate(next);
      setUrlParams(next.dir, next.openFile);
    },
    [navNavigate, setUrlParams, dir, openFile],
  );
  const goBack = useCallback(() => {
    if (!canGoBack) return;
    const target = navGoBack();
    // In-app back: replace the URL (the browser history already has this
    // state from the original navigation push).
    setUrlParams(target.dir, target.openFile, { replace: true });
  }, [canGoBack, navGoBack, setUrlParams]);
  const goForward = useCallback(() => {
    if (!canGoForward) return;
    const target = navGoForward();
    // In-app forward: replace the URL (same reason as goBack above).
    setUrlParams(target.dir, target.openFile, { replace: true });
  }, [canGoForward, navGoForward, setUrlParams]);

  // URL → nav state: browser back/forward changed the URL externally. It runs
  // only when the URL changes: the router renders a pushed location after the
  // view it was pushed for, so our own pushes (navigate/goBack/goForward
  // above, the step-up below) arrive already showing the view, and pass.
  // Uses `jumpTo` (not `navNavigate`) so the external change replaces the
  // current entry instead of pushing, which would corrupt the internal
  // back/forward stack.
  //
  // When the user has unsaved edits, browser back/forward is intercepted:
  // restore the URL (so the browser's address bar stays correct) and show
  // the discard confirmation dialog instead of navigating immediately.
  const [hasDraft, setHasDraft] = useState(false);
  const [discardConfirmOpen, setDiscardConfirmOpen] = useState(false);
  type PendingAction =
    | { type: "navigate"; state: NavState }
    | { type: "close" }
    | { type: "back" }
    | { type: "forward" }
    | null;
  const pendingActionRef = useRef<PendingAction>(null);
  const hasDraftRef = useRef(false);
  hasDraftRef.current = hasDraft;

  const routerNavigate = useRouterNavigate();

  useEffect(() => {
    const { dir, openFile } = navRef.current;
    if (urlParams.dir === dir && urlParams.file === openFile) return;
    const next: NavState = { dir: urlParams.dir, openFile: urlParams.file };
    if (hasDraftRef.current) {
      // Unsaved changes — block the external navigation. Restore the URL to
      // the current internal state and show the discard confirmation instead.
      const loc = window.location;
      const params = new URLSearchParams(loc.search);
      if (dir === "") {
        params.delete("dir");
      } else {
        params.set("dir", dir);
      }
      if (openFile === null) {
        params.delete("file");
      } else {
        params.set("file", openFile);
      }
      const search = params.toString();
      routerNavigate(
        `${loc.pathname}${search ? `?${search}` : ""}${loc.hash}`,
        { replace: true },
      );
      pendingActionRef.current = { type: "navigate", state: next };
      setDiscardConfirmOpen(true);
      return;
    }
    jumpTo(next);
  }, [urlParams.dir, urlParams.file, jumpTo, routerNavigate]);

  // Gate in-app navigation: check hasDraft before navigating.
  const guardedNavigate = useCallback(
    (next: NavState) => {
      if (hasDraft && (next.dir !== dir || next.openFile !== openFile)) {
        pendingActionRef.current = { type: "navigate", state: next };
        setDiscardConfirmOpen(true);
        return;
      }
      navigate(next);
    },
    [hasDraft, dir, openFile, navigate],
  );

  const guardedGoBack = useCallback(() => {
    if (hasDraft) {
      pendingActionRef.current = { type: "back" };
      setDiscardConfirmOpen(true);
      return;
    }
    goBack();
  }, [hasDraft, goBack]);

  const guardedGoForward = useCallback(() => {
    if (hasDraft) {
      pendingActionRef.current = { type: "forward" };
      setDiscardConfirmOpen(true);
      return;
    }
    goForward();
  }, [hasDraft, goForward]);

  // Close the open file. Behind a draft, Discard closes it in the folder the
  // tab shows then, not the one it showed when asked: a step-up out of a
  // folder a change emptied moves the tab while the prompt is open (#4714,
  // #4717).
  const guardedClose = useCallback(() => {
    if (hasDraft) {
      pendingActionRef.current = { type: "close" };
      setDiscardConfirmOpen(true);
      return;
    }
    navigate({ dir, openFile: null });
  }, [hasDraft, dir, navigate]);

  const confirmDiscard = useCallback(() => {
    setDiscardConfirmOpen(false);
    setHasDraft(false);
    const pending = pendingActionRef.current;
    pendingActionRef.current = null;
    if (!pending) return;
    switch (pending.type) {
      case "back":
        goBack();
        break;
      case "forward":
        goForward();
        break;
      case "navigate":
        navigate(pending.state);
        break;
      case "close":
        navigate({ dir: navRef.current.dir, openFile: null });
        break;
    }
  }, [navigate, goBack, goForward]);

  const cancelDiscard = useCallback(() => {
    setDiscardConfirmOpen(false);
    pendingActionRef.current = null;
  }, []);

  // beforeunload: browser tab close / refresh / full-page navigation.
  useEffect(() => {
    if (!hasDraft) return;
    const handler = (e: BeforeUnloadEvent) => {
      e.preventDefault();
    };
    window.addEventListener("beforeunload", handler);
    return () => window.removeEventListener("beforeunload", handler);
  }, [hasDraft]);

  const [contentDirNotice, setContentDirNotice] = useState(false);

  // Multi-select: track selected file paths and the last-clicked index for
  // shift-click range selection. Selection clears on directory change.
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const lastClickedIdx = useRef<number | null>(null);

  // Track the previous dir to clear selection when it changes (including
  // back/forward navigation).
  const prevDirRef = useRef(dir);
  useEffect(() => {
    if (prevDirRef.current !== dir) {
      prevDirRef.current = dir;
      setSelected(new Set());
      lastClickedIdx.current = null;
    }
  }, [dir]);

  // Reset hasDraft when the open file changes or becomes null (e.g. the
  // Viewer unmounts after a delete/rename closes it). Without this, a
  // stale hasDraft=true would block subsequent navigation.
  const prevOpenFileRef = useRef(openFile);
  useEffect(() => {
    if (prevOpenFileRef.current !== openFile) {
      prevOpenFileRef.current = openFile;
      setHasDraft(false);
    }
  }, [openFile]);

  /** Navigate to a new directory, pushing it onto the history stack. */
  const navigateDir = (next: string) => {
    guardedNavigate({ dir: next, openFile: null });
  };

  const onError = (error: unknown) => {
    if (onForbidden(error)) {
      return;
    }
    if (isContentDirProtected(error)) {
      setContentDirNotice(true);
      return;
    }
    const presentation = fileOperationErrorPresentation(error);
    showToast(
      t(presentation.key, presentation.params),
      "error",
      undefined,
      presentation.detail,
    );
  };

  const listKey = ["files", "list", communityId, server.id, dir];
  const listing = useQuery({
    queryKey: listKey,
    enabled: canRead,
    queryFn: ({ signal }) =>
      api.get(
        `${filesBase(communityId, server.id)}?path=${encodeURIComponent(dir)}&list=true` as never,
        { signal },
      ) as Promise<DirListing>,
  });
  const listingState = classifyQueryResult(listing);

  // On the object backend a folder exists only while it holds a file, so the
  // delete or move of its last one removes it, and a parent that held only it
  // (docs/app/STORAGE.md Section 3.4). Its listing then answers 404, and the
  // failed refetch keeps the old listing on screen (#4271). Step up instead,
  // like in-app Back: no new history entry, and the URL is replaced. Each
  // parent that is gone too answers 404 in turn, until one lists. The root
  // always lists. A 404 still held from an earlier fetch waits for the
  // current one.
  const listingGone =
    dir !== "" &&
    !listing.isFetching &&
    listing.error instanceof ApiError &&
    listing.error.status === 404;
  useEffect(() => {
    if (!listingGone) return;
    const parent = parentDir(dir);
    jumpTo({ dir: parent, openFile });
    setUrlParams(parent, openFile, { replace: true });
  }, [listingGone, dir, openFile, jumpTo, setUrlParams]);

  const refetchList = () =>
    queryClient.invalidateQueries({ queryKey: listKey });

  // A delete, rename or rollback the store stopped answering during may have
  // landed in part or in full (#3317): say so, fetch the listing again, and
  // run `refresh`, which updates the rest of the tab as the change's success
  // would, so the tab shows what stands. Any other failure is the tab's usual
  // toast.
  const onChangeError = (error: unknown, refresh?: () => void) => {
    const presentation = fileChangeErrorPresentation(error);
    if (presentation === undefined) {
      onError(error);
      return;
    }
    showToast(t(presentation.key), "error");
    refetchList();
    refresh?.();
  };

  // What a delete, rename or move took since the last search, left out of its
  // hits: such a hit would only open a missing file.
  const [deletedHits, setDeletedHits] = useState<string[]>([]);

  // A delete, rename or move took `paths` away. What is one of them, or lies
  // inside one, leaves the search hits until the next search and the
  // selection, and the open file closes. Through guardedClose, so an unsaved
  // draft asks first; a change to another file leaves it open (#4490).
  // A change finishes renders after it began, and the user may have opened
  // another file, typed a draft or entered another folder meanwhile. Its
  // caller holds the closure of the render it began in, so this reads the
  // latest render's state through a ref (#4492).
  const onTakenRef = useRef((_paths: string[]) => {});
  onTakenRef.current = (paths: string[]) => {
    setDeletedHits((hits) => [...hits, ...paths]);
    const taken = (p: string) =>
      paths.some((path) => p === path || p.startsWith(`${path}/`));
    setSelected((current) => new Set([...current].filter((p) => !taken(p))));
    if (openFile !== null && taken(openFile)) {
      guardedClose();
    }
  };
  const onTaken = (paths: string[]) => onTakenRef.current(paths);

  const serverId = server.id;

  // Upload state lifted so the drop zone and context menu can share it.
  const progress = useUploadProgress();
  const [uploadPreparing, setUploadPreparing] = useState(false);

  // Overwrite confirmation dialog state — promise-based so callers can await.
  const [overwritePrompt, setOverwritePrompt] = useState<{
    fileName: string;
    showApplyAll: boolean;
    resolve: (result: {
      action: "overwrite" | "skip" | "cancel";
      applyAll: boolean;
    }) => void;
  } | null>(null);

  // `dir` is the folder the file was chosen in, held through the overwrite
  // prompt, so a Back or Forward while it is open does not move the upload.
  const upload = useMutation({
    mutationFn: ({ file, dir }: { file: File; dir: string }) => {
      const form = new FormData();
      form.append("file", file);
      const signal = progress.start(file.size);
      return postFormWithProgress(
        `${apiPath(
          "/api/communities/{community_id}/servers/{server_id}/files/upload",
          { community_id: communityId, server_id: serverId },
        )}?path=${encodeURIComponent(dir)}&extract=false` as never,
        form,
        progress.onProgress,
        signal,
      );
    },
    onSuccess: () => {
      progress.reset();
      showToast(t("files.uploaded"), "success");
      refetchList();
    },
    onError: (error) => {
      progress.reset();
      if (isUploadAbortError(error)) return;
      onError(error);
    },
  });

  /** Move files via POST /files/rename. Handles multi-select. */
  const moveFiles = async (paths: string[], destDir: string) => {
    let movedAny = false;
    // Moved, or may have been (#3317): the open file closes if among them.
    const taken: string[] = [];
    for (const from of paths) {
      const name = from.split("/").at(-1) ?? from;
      const to = destDir === "" ? name : `${destDir}/${name}`;
      // Skip no-op moves: dropping onto the item's current parent (from === to)
      // or dropping a folder onto itself, where the drop target IS the dragged
      // folder (from === destDir). Both avoid a doomed API call and toast (#1470).
      if (from === to || from === destDir) continue;
      try {
        await api.post(
          apiPath(
            "/api/communities/{community_id}/servers/{server_id}/files/rename",
            { community_id: communityId, server_id: serverId },
          ),
          { body: JSON.stringify({ from, to }) },
        );
        movedAny = true;
        taken.push(from);
      } catch (error) {
        if (
          error instanceof ApiError &&
          error.status === 409 &&
          error.reason === "destination_exists"
        ) {
          showToast(t("files.error.moveConflict", { name }), "error");
        } else {
          onChangeError(error);
          if (fileChangeErrorPresentation(error) !== undefined) {
            taken.push(from);
          }
        }
      }
    }
    if (movedAny) {
      showToast(t("files.moved"), "success");
      refetchList();
      setSelected(new Set());
    }
    onTaken(taken);
  };

  // Stable refs for callbacks used in onDrop to avoid re-creating the handler
  // on every render (onError/refetchList are not wrapped in useCallback).
  const onErrorRef = useRef(onError);
  onErrorRef.current = onError;
  const refetchListRef = useRef(refetchList);
  refetchListRef.current = refetchList;
  const listingDataRef = useRef(listing.data);
  listingDataRef.current = listing.data;

  // Drag-and-drop state for the file-tree drop zone.
  const dragCounter = useRef(0);
  const [dragOver, setDragOver] = useState(false);
  const dropEnabled = canEdit && !notAtRest && !held;

  const onDragEnter = useCallback(
    (e: React.DragEvent) => {
      e.preventDefault();
      if (
        !dropEnabled ||
        e.dataTransfer.types.includes("application/x-file-move")
      )
        return;
      dragCounter.current += 1;
      if (dragCounter.current === 1) setDragOver(true);
    },
    [dropEnabled],
  );

  const onDragLeave = useCallback(
    (e: React.DragEvent) => {
      e.preventDefault();
      if (
        !dropEnabled ||
        e.dataTransfer.types.includes("application/x-file-move")
      )
        return;
      dragCounter.current -= 1;
      if (dragCounter.current === 0) setDragOver(false);
    },
    [dropEnabled],
  );

  const onDragOver = useCallback((e: React.DragEvent) => {
    e.preventDefault();
  }, []);

  const onDrop = useCallback(
    async (e: React.DragEvent) => {
      e.preventDefault();
      dragCounter.current = 0;
      setDragOver(false);
      if (!dropEnabled) return;
      // Ignore internal file-move drags — those are handled by folder/crumb targets.
      if (e.dataTransfer.types.includes("application/x-file-move")) return;

      // ── Phase 1: synchronous — collect from DataTransfer BEFORE any yield ──
      // The browser clears DataTransfer after the synchronous event handler
      // completes, so all access to e.dataTransfer.items / .files must happen
      // before the first await. FileSystemDirectoryEntry objects obtained via
      // webkitGetAsEntry() survive beyond the event — they are independent DOM
      // objects and can be read asynchronously later.
      const droppedFiles: File[] = [];
      const droppedDirs: FileSystemDirectoryEntry[] = [];

      if (e.dataTransfer.items) {
        for (const item of e.dataTransfer.items) {
          if (item.kind !== "file") continue;
          // getAsFile() must be called BEFORE webkitGetAsEntry() — some
          // browsers (Chrome) "consume" the DataTransferItem when
          // webkitGetAsEntry() is called, causing getAsFile() to return null.
          const file = item.getAsFile();
          const entry = item.webkitGetAsEntry?.();
          if (entry?.isDirectory) {
            droppedDirs.push(entry as FileSystemDirectoryEntry);
          } else if (file) {
            droppedFiles.push(file);
          }
        }
      } else {
        droppedFiles.push(...Array.from(e.dataTransfer.files));
      }

      if (droppedFiles.length === 0 && droppedDirs.length === 0) return;

      // Snapshot the current listing entries BEFORE any async yield. The ref
      // is updated on every render, so an intervening re-render (e.g. from a
      // React Query background refetch triggered by window-focus) could clear
      // it before the overwrite check runs.
      const listingEntries = listingDataRef.current?.entries ?? [];

      // ── Phase 2: async — safe to yield now ──
      // Show immediate feedback before the potentially slow preparation phase.
      setUploadPreparing(true);
      await new Promise((resolve) => setTimeout(resolve, 0));

      // Collect files to upload, resolving directories recursively.
      // `let` because the folder-level overwrite check may filter entries.
      let filesToUpload: Array<{ file: File; targetDir: string }> = [];
      const hasDirectories = droppedDirs.length > 0;

      try {
        // Add regular files collected synchronously.
        for (const file of droppedFiles) {
          filesToUpload.push({ file, targetDir: dir });
        }

        // Recursively read directory contents from saved entries.
        for (const dirEntry of droppedDirs) {
          const dirFiles = await readAllFiles(dirEntry, dirEntry.name);
          for (const { file, relativeDirPath } of dirFiles) {
            const targetDir =
              dir === "" ? relativeDirPath : `${dir}/${relativeDirPath}`;
            filesToUpload.push({ file, targetDir });
          }
        }

        if (filesToUpload.length === 0) {
          setUploadPreparing(false);
          return;
        }

        // Create necessary directories first.
        if (hasDirectories) {
          const uniqueDirs = [
            ...new Set(filesToUpload.map((f) => f.targetDir)),
          ];
          uniqueDirs.sort((a, b) => a.split("/").length - b.split("/").length);
          for (const dirPath of uniqueDirs) {
            try {
              await api.post(
                `${apiPath(
                  "/api/communities/{community_id}/servers/{server_id}/files/directories",
                  { community_id: communityId, server_id: serverId },
                )}?path=${encodeURIComponent(dirPath)}` as never,
              );
            } catch {
              // Directory may already exist — ignore errors.
            }
          }
        }
      } catch (error) {
        setUploadPreparing(false);
        onErrorRef.current(error);
        return;
      }

      // ── Folder-level overwrite check ──
      // When a dropped folder name matches an existing directory in the
      // current listing, warn the user that files inside will be merged.
      if (droppedDirs.length > 0) {
        const existingDirNames = new Set(
          listingEntries
            .filter((e) => e.kind === "directory")
            .map((e) => e.name),
        );
        const conflictingFolders = droppedDirs
          .map((d) => d.name)
          .filter((name) => existingDirNames.has(name));

        if (conflictingFolders.length > 0) {
          setUploadPreparing(false);
          const folderName =
            conflictingFolders.length === 1
              ? conflictingFolders[0]
              : t("files.overwrite.multipleFolders", {
                  count: conflictingFolders.length,
                });
          const { action } = await new Promise<{
            action: "overwrite" | "skip" | "cancel";
            applyAll: boolean;
          }>((resolve) => {
            setOverwritePrompt({
              fileName: folderName,
              showApplyAll: false,
              resolve,
            });
          });
          setOverwritePrompt(null);
          await new Promise((r) => setTimeout(r, 0));

          if (action === "cancel") return;
          if (action === "skip") {
            const conflictSet = new Set(conflictingFolders);
            filesToUpload = filesToUpload.filter(({ targetDir: td }) => {
              const relative = dir === "" ? td : td.slice(dir.length + 1);
              const topFolder = relative.split("/")[0];
              return !conflictSet.has(topFolder);
            });
            if (filesToUpload.length === 0) {
              setUploadPreparing(false);
              return;
            }
          }
        }
      }

      // ── Overwrite check for files landing in the current directory ──
      // Only check files targeting the currently listed directory, since we
      // have listing data for it. Subdirectory uploads (from folder drops)
      // are not checked — they typically create new directories.
      // Uses `listingEntries` (snapshotted before the first yield) instead of
      // reading the ref here, which could be stale after intervening renders.
      const existingNames = new Set(
        listingEntries.filter((e) => e.kind !== "directory").map((e) => e.name),
      );
      const rootConflicts = filesToUpload.filter(
        ({ file, targetDir }) =>
          targetDir === dir && existingNames.has(file.name),
      );
      const hasMultipleConflicts = rootConflicts.length > 1;
      let overwriteAll = false;
      let skipAll = false;
      const skippedFiles = new Set<File>();

      for (const { file, targetDir } of filesToUpload) {
        if (targetDir === dir && existingNames.has(file.name)) {
          if (skipAll) {
            skippedFiles.add(file);
            continue;
          }
          if (!overwriteAll) {
            setUploadPreparing(false);
            const { action, applyAll } = await new Promise<{
              action: "overwrite" | "skip" | "cancel";
              applyAll: boolean;
            }>((resolve) => {
              setOverwritePrompt({
                fileName: file.name,
                showApplyAll: hasMultipleConflicts,
                resolve,
              });
            });
            setOverwritePrompt(null);
            // Yield so React commits the dialog dismissal.
            await new Promise((r) => setTimeout(r, 0));

            if (action === "cancel") return;
            if (applyAll) {
              if (action === "overwrite") overwriteAll = true;
              else skipAll = true;
            }
            if (action === "skip") {
              skippedFiles.add(file);
            }
          }
        }
      }

      const approvedFiles = filesToUpload.filter(({ file }) => {
        if (skippedFiles.has(file)) return false;
        if (file.size > MAX_UPLOAD_BYTES) {
          showToast(t("files.error.tooLarge"), "error");
          return false;
        }
        return true;
      });
      if (approvedFiles.length === 0) {
        setUploadPreparing(false);
        return;
      }

      // Transition from preparing indicator to progress bar. The bar offers
      // Cancel until loaded reaches total, and Cancel here also stops the files
      // not yet sent, so the batch reaches its total only once the last
      // request's body is sent (#5009). A sent request counts its own total,
      // form encoding included; a file not yet sent counts its size plus one
      // byte for the encoding its request has not reported yet.
      let unsentBytes = approvedFiles.reduce(
        (sum, { file }) => sum + file.size + 1,
        0,
      );
      setUploadPreparing(false);
      const signal = progress.start(unsentBytes);
      // Yield to the renderer so React commits the progress-bar state before
      // the upload loop monopolises the main thread.
      await new Promise((resolve) => setTimeout(resolve, 0));

      // Upload the files one request at a time, tracking aggregate progress
      // across the batch. An error answer stops the files after it. Cancel
      // stops the request still sending its body and the files not yet sent,
      // but a request whose body is sent is stored by the API anyway (#5009),
      // so the drop waits for its answer. Either way the drop ends as it does
      // on success: the list is fetched once the last request is answered
      // (#5021, #5022).
      let uploaded = 0;
      const total = approvedFiles.length;
      let cumulativeLoaded = 0;

      for (const { file, targetDir } of approvedFiles) {
        if (signal.aborted) break;
        const fileBaseLoaded = cumulativeLoaded;
        unsentBytes -= file.size + 1;
        const laterBytes = unsentBytes;
        let requestBytes = file.size;
        let bodySent = false;
        const request = new AbortController();
        const cancelRequest = () => {
          if (!bodySent) request.abort();
        };
        signal.addEventListener("abort", cancelRequest);
        const form = new FormData();
        form.append("file", file);
        try {
          await postFormWithProgress(
            `${apiPath(
              "/api/communities/{community_id}/servers/{server_id}/files/upload",
              { community_id: communityId, server_id: serverId },
            )}?path=${encodeURIComponent(targetDir)}&extract=false` as never,
            form,
            (loaded, size) => {
              if (size > 0) requestBytes = size;
              bodySent = loaded >= requestBytes;
              progress.onProgress(
                fileBaseLoaded + loaded,
                fileBaseLoaded + requestBytes + laterBytes,
              );
            },
            request.signal,
          );
          cumulativeLoaded += requestBytes;
          uploaded++;
        } catch (error) {
          if (!isUploadAbortError(error)) onErrorRef.current(error);
          break;
        } finally {
          signal.removeEventListener("abort", cancelRequest);
        }
      }

      // Cancel has reset the bar already, and another upload may hold it now.
      if (!signal.aborted) progress.reset();
      if (uploaded === total) {
        showToast(
          total === 1
            ? t("files.uploaded")
            : t("files.bulk.upload.done", { done: uploaded }),
          "success",
        );
      }
      if (uploaded > 0) refetchListRef.current();
    },
    [dropEnabled, dir, communityId, serverId, showToast, progress],
  );

  // Fallback: any drop anywhere on the document (including outside our zone)
  // or a drag cancellation should reset the overlay. The `dragleave` approach
  // with `relatedTarget === null` was unreliable and could leave the overlay
  // stuck on repeated folder drags.
  useEffect(() => {
    const resetDrag = () => {
      dragCounter.current = 0;
      setDragOver(false);
    };
    document.addEventListener("drop", resetDrag);
    document.addEventListener("dragend", resetDrag);
    return () => {
      document.removeEventListener("drop", resetDrag);
      document.removeEventListener("dragend", resetDrag);
    };
  }, []);

  // Internal clipboard for copy/paste (issue #1465). Stores full relative
  // paths of copied files. Persists across directory changes.
  const [clipboard, setClipboard] = useState<string[]>([]);

  // Keyboard-triggered delete/rename (issue #1465). These are separate from
  // the inline button flows in Listing so the parent can drive them from
  // keydown without refactoring Listing's internal state. Each holds the
  // paths it acts on from the key press, so a Back or Forward while its
  // dialog is open, which clears the selection, does not change them.
  const [kbDeleting, setKbDeleting] = useState<string[] | null>(null);
  const [kbRenaming, setKbRenaming] = useState<string | null>(null);

  // Each path is taken as its delete lands, so one that fails part way takes
  // the paths before it and leaves the rest, the failed one and those never
  // sent. A failure that may have landed takes the failed path with the
  // refresh.
  const kbDelete = useMutation({
    mutationFn: async (paths: string[]) => {
      for (const path of paths) {
        try {
          await api.delete(
            `${filesBase(communityId, serverId)}?path=${encodeURIComponent(path)}` as never,
          );
        } catch (error) {
          onChangeError(error, () => onTaken([path]));
          throw error;
        }
        onTaken([path]);
      }
    },
    onSuccess: () => {
      showToast(t("files.deleted"), "success");
      setKbDeleting(null);
      setSelected(new Set());
      refetchList();
    },
    onError: () => {
      setKbDeleting(null);
      refetchList();
    },
  });

  // The viewer's delete of the open file. A file the listing leaves out, a
  // `.dir` file found by a search say, has no row to delete it from. The path
  // is held from the click, so a Back or Forward while the confirm is open
  // does not change what it deletes.
  const [viewerDeleting, setViewerDeleting] = useState<string | null>(null);
  const viewerDelete = useMutation({
    mutationFn: (path: string) =>
      api.delete(
        `${filesBase(communityId, serverId)}?path=${encodeURIComponent(path)}` as never,
      ),
    onSuccess: (_data, path) => {
      showToast(t("files.deleted"), "success");
      setViewerDeleting(null);
      refetchList();
      onTaken([path]);
    },
    onError: (error, path) => {
      setViewerDeleting(null);
      onChangeError(error, () => onTaken([path]));
    },
  });

  /** Paste copied files into the current directory (download + upload). */
  const pasteFilesRef = useRef(async () => {});
  pasteFilesRef.current = async () => {
    if (clipboard.length === 0) return;
    const existingNames = new Set(
      (listing.data?.entries ?? [])
        .filter((e) => e.kind !== "directory")
        .map((e) => e.name),
    );
    const total = clipboard.length;
    let pasted = 0;
    for (const srcPath of clipboard) {
      const name = srcPath.split("/").at(-1) ?? srcPath;
      // Overwrite confirmation — same check as the context-menu upload path.
      if (existingNames.has(name)) {
        const { action } = await new Promise<{
          action: "overwrite" | "skip" | "cancel";
          applyAll: boolean;
        }>((resolve) => {
          setOverwritePrompt({ fileName: name, showApplyAll: false, resolve });
        });
        setOverwritePrompt(null);
        if (action === "cancel") return;
        if (action === "skip") continue;
      }
      try {
        const blob = await fetchFileBlob(
          `${apiPath(
            "/api/communities/{community_id}/servers/{server_id}/files/download",
            { community_id: communityId, server_id: serverId },
          )}?path=${encodeURIComponent(srcPath)}`,
        );
        if (blob.size > MAX_UPLOAD_BYTES) {
          showToast(t("files.error.tooLarge"), "error");
          continue;
        }
        const file = new File([blob], name);
        const form = new FormData();
        form.append("file", file);
        await postFormWithProgress(
          `${apiPath(
            "/api/communities/{community_id}/servers/{server_id}/files/upload",
            { community_id: communityId, server_id: serverId },
          )}?path=${encodeURIComponent(dir)}&extract=false` as never,
          form,
          () => {},
        );
        pasted++;
      } catch (error) {
        if (error instanceof DownloadTooLargeError) {
          showToast(
            t("files.error.downloadTooLarge", {
              size: humanizeBytes(error.size),
            }),
            "error",
          );
        } else {
          onError(error);
        }
      }
    }
    if (pasted > 0) {
      showToast(
        total === 1
          ? t("files.pasted")
          : t("files.bulk.upload.done", { done: pasted }),
        "success",
      );
      refetchList();
    }
  };

  // Keyboard shortcuts: Delete/Backspace, F2, Ctrl+A, Escape, Ctrl+C, Ctrl+V, arrows.
  useEffect(() => {
    const handler = (e: KeyboardEvent) => {
      // While a modal is open, its keys are the dialog's, not the listing's
      // behind it (#3920). A key the IME is composing with is the IME's
      // (#3993).
      if (topmostDialog() !== null || isComposing(e)) {
        return;
      }
      // Skip when a text field / textarea / contenteditable is focused — the
      // user is typing, not issuing a file command. A checkbox or another
      // control lets the keys through: a click on a row's checkbox focuses
      // it, and the keys act on the selection it just made (#4785).
      const target = e.target as HTMLElement;
      if (
        (target instanceof HTMLInputElement &&
          !NON_TEXT_INPUT_TYPES.has(target.type)) ||
        target.tagName === "TEXTAREA" ||
        target.isContentEditable
      ) {
        return;
      }
      // Nor while the context menu or the stop menu is open: its keys are the
      // menu's (#3971). Only these two count, so no other menu in the page
      // can switch the shortcuts off.
      if (document.querySelector(".file-context-menu, .stop-menu") !== null) {
        return;
      }

      if (e.key === "Delete" || e.key === "Backspace") {
        if (selected.size > 0 && canEdit && !notAtRest && !held) {
          e.preventDefault();
          setKbDeleting(Array.from(selected));
        }
        return;
      }

      if (e.key === "F2") {
        if (
          selected.size === 1 &&
          canEdit &&
          !notAtRest &&
          !held &&
          listing.data
        ) {
          e.preventDefault();
          const selectedPath = Array.from(selected)[0];
          const name = selectedPath.split("/").at(-1) ?? selectedPath;
          const entry = listing.data.entries.find((en) => en.name === name);
          if (entry) {
            setKbRenaming(selectedPath);
          }
        }
        return;
      }

      if (e.key === "a" && (e.ctrlKey || e.metaKey)) {
        if (listing.data) {
          e.preventDefault();
          setSelected(
            new Set(
              listing.data.entries
                .filter(openable)
                .map((en) => joinPath(dir, en.name)),
            ),
          );
        }
        return;
      }

      if (e.key === "c" && (e.ctrlKey || e.metaKey)) {
        if (selected.size > 0 && listing.data) {
          e.preventDefault();
          // Only regular files can be copied (pasted by download + upload).
          const fileNames = new Set(
            listing.data.entries
              .filter((en) => en.kind === "file")
              .map((en) => en.name),
          );
          const files = Array.from(selected).filter((p) => {
            const name = p.split("/").at(-1) ?? p;
            return fileNames.has(name);
          });
          if (files.length > 0) {
            setClipboard(files);
            showToast(t("files.copied"), "success");
          }
        }
        return;
      }

      if (e.key === "v" && (e.ctrlKey || e.metaKey)) {
        if (clipboard.length > 0 && canEdit && !notAtRest && !held) {
          e.preventDefault();
          void pasteFilesRef.current();
        }
        return;
      }

      if (e.key === "Escape") {
        // An Escape a menu already handled keeps the selection (#3920,
        // #3971).
        if (selected.size > 0 && !e.defaultPrevented) {
          setSelected(new Set());
        }
        return;
      }

      if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        // A radio moves its group's choice with the arrows.
        if (target instanceof HTMLInputElement && target.type === "radio") {
          return;
        }
        if (!listing.data || listing.data.entries.length === 0) return;
        e.preventDefault();
        // Only the rows that open are focusable; a symlink or special file is
        // shown as plain text and skipped (issue #3359).
        const buttons = Array.from(
          document.querySelectorAll<HTMLElement>(".file-list button.file-name"),
        );
        if (buttons.length === 0) return;
        const focused = document.activeElement;
        const currentIdx = buttons.indexOf(focused as HTMLElement);
        let nextIdx: number;
        if (currentIdx === -1) {
          nextIdx = e.key === "ArrowDown" ? 0 : buttons.length - 1;
        } else {
          nextIdx =
            e.key === "ArrowDown"
              ? Math.min(currentIdx + 1, buttons.length - 1)
              : Math.max(currentIdx - 1, 0);
        }
        buttons[nextIdx].focus();
      }
    };

    document.addEventListener("keydown", handler);
    return () => document.removeEventListener("keydown", handler);
  }, [
    selected,
    canEdit,
    notAtRest,
    held,
    listing.data,
    dir,
    clipboard,
    showToast,
  ]);

  if (!canRead) {
    return <p className="field-error">{t("files.denied")}</p>;
  }

  const enter = (entry: DirEntry) => {
    const next = joinPath(dir, entry.name);
    if (entry.kind === "directory") {
      guardedNavigate({ dir: next, openFile: null });
    } else {
      guardedNavigate({ dir, openFile: next });
    }
  };

  // Point the browser at the hit's parent directory and open it in the viewer.
  const openHit = (path: string) => {
    guardedNavigate({ dir: parentDir(path), openFile: path });
  };

  return (
    <section className="files">
      {notAtRest && (
        <div className="notice info">{t("files.runningNotice")}</div>
      )}
      {held && <div className="notice info">{t(heldReason)}</div>}
      {contentDirNotice && (
        <ContentDirNotice
          serverType={server.server_type}
          onDismiss={() => setContentDirNotice(false)}
        />
      )}
      <SearchBox
        communityId={communityId}
        serverId={server.id}
        deleted={deletedHits}
        onSearch={() => setDeletedHits([])}
        onOpen={openHit}
        onError={onError}
      />
      <Toolbar
        communityId={communityId}
        serverId={serverId}
        canEdit={canEdit}
        maxBulkDownloadBytes={maxBulkDownloadBytes}
        running={notAtRest}
        held={held}
        heldReason={heldReason}
        onChanged={refetchList}
        onTaken={onTaken}
        onError={onError}
        onChangeError={onChangeError}
        selected={selected}
        dir={dir}
        entries={listing.data?.entries ?? []}
        totalCount={listing.data?.entries.filter(openable).length ?? 0}
        onSelectAll={() => {
          if (listing.data) {
            setSelected(
              new Set(
                listing.data.entries
                  .filter(openable)
                  .map((e) => joinPath(dir, e.name)),
              ),
            );
          }
        }}
        onDeselectAll={() => setSelected(new Set())}
        onClearSelection={() => setSelected(new Set())}
      />
      <div className="file-nav">
        <button
          type="button"
          className="btn sm ghost"
          disabled={!canGoBack}
          onClick={guardedGoBack}
          aria-label={t("files.nav.back")}
        >
          &larr;
        </button>
        <button
          type="button"
          className="btn sm ghost"
          disabled={!canGoForward}
          onClick={guardedGoForward}
          aria-label={t("files.nav.forward")}
        >
          &rarr;
        </button>
        <Crumbs
          dir={dir}
          serverName={server.name}
          onNavigate={navigateDir}
          dropEnabled={dropEnabled}
          onMoveTo={moveFiles}
        />
      </div>
      {uploadPreparing && !progress.active && (
        <div className="upload-preparing">{t("files.upload.preparing")}</div>
      )}
      {progress.active && (
        <UploadProgress
          loaded={progress.loaded}
          total={progress.total}
          percent={progress.percent}
          elapsedMs={progress.elapsedMs}
          onCancel={progress.cancel}
        />
      )}
      <div className={`file-layout${openFile !== null ? " two-pane" : ""}`}>
        {/* biome-ignore lint/a11y/noStaticElementInteractions: drop zone uses drag events only; keyboard upload is via the Files menu, which Shift+F10 or the ContextMenu key opens on a row's focused control, and an empty folder's message button opens */}
        <div
          className={`card file-tree${dragOver ? " drop-zone-active" : ""}`}
          onDragEnter={onDragEnter}
          onDragLeave={onDragLeave}
          onDragOver={onDragOver}
          onDrop={onDrop}
        >
          {dragOver && (
            <div className="drop-zone-overlay">
              <span>{t("files.dropZone")}</span>
            </div>
          )}
          {listingState.kind === "pending" ? (
            <p className="sub">{t("files.loading")}</p>
          ) : /* Error only when there is nothing to show (initial load
               failed). A failed background refetch retains `data`, so
               the cached listing keeps rendering through transient API
               blips (#1805). */
          listingState.kind === "error" ? (
            <p className="field-error">
              {t(fileListErrorPresentation(listing.error).key)}
            </p>
          ) : (
            <Listing
              listing={listingState.data}
              dir={dir}
              communityId={communityId}
              serverId={serverId}
              canEdit={canEdit}
              running={notAtRest}
              held={held}
              openFile={openFile}
              onEnter={enter}
              onChanged={refetchList}
              onTaken={onTaken}
              onError={onError}
              onChangeError={onChangeError}
              selected={selected}
              onSelectionChange={setSelected}
              lastClickedIdx={lastClickedIdx}
              dropEnabled={dropEnabled}
              onMoveTo={moveFiles}
              onUpload={upload}
              hasClipboard={clipboard.length > 0}
              onCopy={(paths) => {
                setClipboard(paths);
                showToast(t("files.copied"), "success");
              }}
              onPaste={() => void pasteFilesRef.current()}
              onBeforeUpload={async (fileName) => {
                const exists = (listing.data?.entries ?? []).some(
                  (e) => e.kind !== "directory" && e.name === fileName,
                );
                if (!exists) return true;
                const { action } = await new Promise<{
                  action: "overwrite" | "skip" | "cancel";
                  applyAll: boolean;
                }>((resolve) => {
                  setOverwritePrompt({
                    fileName,
                    showApplyAll: false,
                    resolve,
                  });
                });
                setOverwritePrompt(null);
                return action === "overwrite";
              }}
              onExtract={(file) => {
                const form = new FormData();
                form.append("file", file);
                const signal = progress.start(file.size);
                postFormWithProgress(
                  `${apiPath(
                    "/api/communities/{community_id}/servers/{server_id}/files/upload",
                    { community_id: communityId, server_id: serverId },
                  )}?path=${encodeURIComponent(dir)}&extract=true` as never,
                  form,
                  progress.onProgress,
                  signal,
                ).then(
                  () => {
                    progress.reset();
                    showToast(t("files.uploaded"), "success");
                    refetchList();
                  },
                  (error) => {
                    progress.reset();
                    if (isUploadAbortError(error)) return;
                    onError(error);
                  },
                );
              }}
            />
          )}
        </div>
        {openFile !== null && (
          <div className="card file-viewer">
            <Viewer
              key={openFile}
              path={openFile}
              communityId={communityId}
              serverId={server.id}
              mcVersion={server.mc_version}
              canEdit={canEdit}
              can={can}
              running={notAtRest}
              held={held}
              heldReason={heldReason}
              fileSize={
                listing.data?.entries.find(
                  (e) => joinPath(dir, e.name) === openFile,
                )?.size
              }
              onClose={guardedClose}
              onDelete={() => setViewerDeleting(openFile)}
              onError={onError}
              onChangeError={onChangeError}
              onDraftChange={setHasDraft}
            />
          </div>
        )}
      </div>
      <SimpleConfirmDialog
        open={viewerDeleting !== null}
        title={t("files.delete.dialogTitle")}
        body={t("files.delete.dialogBody")}
        confirmLabel={t("files.delete.confirm")}
        busy={viewerDelete.isPending}
        onConfirm={() =>
          viewerDeleting !== null && viewerDelete.mutate(viewerDeleting)
        }
        onClose={() => setViewerDeleting(null)}
      />
      <SimpleConfirmDialog
        open={kbDeleting !== null}
        title={t("files.delete.dialogTitle")}
        body={
          kbDeleting !== null && kbDeleting.length > 1
            ? t("files.bulk.delete.dialogBody", { count: kbDeleting.length })
            : t("files.delete.dialogBody")
        }
        confirmLabel={t("files.delete.confirm")}
        busy={kbDelete.isPending}
        onConfirm={() => kbDeleting !== null && kbDelete.mutate(kbDeleting)}
        onClose={() => setKbDeleting(null)}
      />
      {kbRenaming !== null && (
        <RenameDialog
          path={kbRenaming}
          communityId={communityId}
          serverId={serverId}
          onClose={() => setKbRenaming(null)}
          onRenamed={(taken) => {
            setKbRenaming(null);
            refetchList();
            onTaken(taken);
          }}
          onError={(error, taken) => onChangeError(error, () => onTaken(taken))}
        />
      )}
      <SimpleConfirmDialog
        open={discardConfirmOpen}
        title={t("files.unsaved.title")}
        body={t("files.unsaved.body")}
        confirmLabel={t("files.unsaved.discard")}
        onConfirm={confirmDiscard}
        onClose={cancelDiscard}
      />
      {overwritePrompt !== null && (
        <OverwriteConfirmDialog
          fileName={overwritePrompt.fileName}
          showApplyAll={overwritePrompt.showApplyAll}
          onOverwrite={(applyAll) =>
            overwritePrompt.resolve({ action: "overwrite", applyAll })
          }
          onSkip={(applyAll) =>
            overwritePrompt.resolve({ action: "skip", applyAll })
          }
          onCancel={() =>
            overwritePrompt.resolve({ action: "cancel", applyAll: false })
          }
        />
      )}
    </section>
  );
}

// ── Breadcrumbs ──────────────────────────────────────────────────────────────

function Crumbs({
  dir,
  serverName,
  onNavigate,
  dropEnabled,
  onMoveTo,
}: {
  dir: string;
  serverName: string;
  onNavigate: (path: string) => void;
  dropEnabled: boolean;
  onMoveTo: (paths: string[], destDir: string) => Promise<void>;
}) {
  const [dropTarget, setDropTarget] = useState<string | null>(null);

  const crumbDrop = (targetDir: string) => ({
    onDragOver: (e: React.DragEvent) => {
      if (
        !dropEnabled ||
        !e.dataTransfer.types.includes("application/x-file-move")
      )
        return;
      e.preventDefault();
      setDropTarget(targetDir);
    },
    onDragLeave: () => setDropTarget(null),
    onDrop: (e: React.DragEvent) => {
      e.preventDefault();
      e.stopPropagation();
      setDropTarget(null);
      if (!dropEnabled) return;
      const raw = e.dataTransfer.getData("application/x-file-move");
      if (!raw) return;
      const paths = JSON.parse(raw) as string[];
      void onMoveTo(paths, targetDir);
    },
  });

  return (
    <div className="file-crumbs">
      {"/ "}
      <button
        type="button"
        className={`crumb${dropTarget === "" ? " drop-target" : ""}`}
        onClick={() => onNavigate("")}
        {...crumbDrop("")}
      >
        {serverName}
      </button>
      {breadcrumbs(dir).map((crumb) => (
        <span key={crumb.path}>
          {" / "}
          <button
            type="button"
            className={`crumb${dropTarget === crumb.path ? " drop-target" : ""}`}
            onClick={() => onNavigate(crumb.path)}
            {...crumbDrop(crumb.path)}
          >
            {crumb.name}
          </button>
        </span>
      ))}
    </div>
  );
}

// ── Content-dir redirect notice ─────────────────────────────────────────────

function ContentDirNotice({
  serverType,
  onDismiss,
}: {
  serverType: string;
  onDismiss: () => void;
}) {
  const noun = contentTabNoun(serverType);
  const message = t("files.error.contentDirProtected").replace(
    /\{noun\}/g,
    noun,
  );
  const linkLabel = t("files.error.goToContentTab").replace(/\{noun\}/g, noun);

  return (
    <div className="notice warn" role="alert">
      <span>{message}</span> <a href="#plugins">{linkLabel}</a>
      <button
        type="button"
        className="btn sm ghost"
        onClick={onDismiss}
        aria-label={t("common.close")}
      >
        {t("common.close")}
      </button>
    </div>
  );
}

// ── Search box ───────────────────────────────────────────────────────────────

function SearchBox({
  communityId,
  serverId,
  deleted,
  onSearch,
  onOpen,
  onError,
}: {
  communityId: string;
  serverId: string;
  /** Paths a delete, rename or move took since the last search: the hits
   * they are, or hold, are left out. */
  deleted: string[];
  /** A new search starts: its hits are read afresh. */
  onSearch: () => void;
  onOpen: (path: string) => void;
  onError: (error: unknown) => void;
}) {
  const [query, setQuery] = useState("");
  const [by, setBy] = useState<"name" | "content">("name");

  const search = useMutation({
    mutationFn: () =>
      api.post(
        apiPath(
          "/api/communities/{community_id}/servers/{server_id}/files/search",
          { community_id: communityId, server_id: serverId },
        ),
        {
          body: JSON.stringify({ query: query.trim(), by, max_results: 100 }),
        },
      ) as Promise<SearchResult>,
    onError,
  });

  const results = search.data;
  const hits = (results?.paths ?? []).filter(
    (path) =>
      !deleted.some((gone) => path === gone || path.startsWith(`${gone}/`)),
  );

  return (
    <div className="files-search">
      <form
        className="files-search-row"
        onSubmit={(e) => {
          e.preventDefault();
          onSearch();
          search.mutate();
        }}
      >
        <input
          type="search"
          className="files-search-input"
          aria-label={t("files.search.label")}
          placeholder={t("files.search.placeholder")}
          value={query}
          onChange={(e) => setQuery(e.target.value)}
        />
        <label className="files-search-by">
          <input
            type="radio"
            name="search-by"
            checked={by === "name"}
            onChange={() => setBy("name")}
          />
          {t("files.search.byName")}
        </label>
        <label className="files-search-by">
          <input
            type="radio"
            name="search-by"
            checked={by === "content"}
            onChange={() => setBy("content")}
          />
          {t("files.search.byContent")}
        </label>
        <button
          type="submit"
          className="btn sm"
          disabled={query.trim().length === 0 || search.isPending}
        >
          {t("files.search.submit")}
        </button>
      </form>
      {search.isError && (
        <p className="field-error">{t("files.search.error")}</p>
      )}
      {results !== undefined &&
        (hits.length === 0 ? (
          <p className="sub">{t("files.search.empty")}</p>
        ) : (
          <>
            {results.truncated && (
              <p className="field-hint">{t("files.search.truncated")}</p>
            )}
            <ul className="files-search-results">
              {hits.map((path) => (
                <li key={path}>
                  <button
                    type="button"
                    className="files-search-hit"
                    onClick={() => onOpen(path)}
                  >
                    /{path}
                  </button>
                </li>
              ))}
            </ul>
          </>
        ))}
    </div>
  );
}

// ── Listing pane ─────────────────────────────────────────────────────────────

function Listing({
  listing,
  dir,
  communityId,
  serverId,
  canEdit,
  running,
  held,
  openFile,
  onEnter,
  onChanged,
  onTaken,
  onError,
  onChangeError,
  selected,
  onSelectionChange,
  lastClickedIdx,
  dropEnabled,
  onMoveTo,
  onUpload,
  hasClipboard,
  onCopy,
  onPaste,
  onBeforeUpload,
  onExtract,
}: {
  listing: DirListing;
  dir: string;
  communityId: string;
  serverId: string;
  canEdit: boolean;
  running: boolean;
  /** At rest, but the stop's Worker still holds the server: no edit applies. */
  held: boolean;
  openFile: string | null;
  onEnter: (entry: DirEntry) => void;
  onChanged: () => void;
  /** These paths were deleted or renamed: they leave the selection, and the
   * open file closes if among them. */
  onTaken: (paths: string[]) => void;
  onError: (error: unknown) => void;
  /** A failed delete or rename: it may have landed (#3317). */
  onChangeError: (error: unknown, refresh?: () => void) => void;
  selected: Set<string>;
  onSelectionChange: (next: Set<string>) => void;
  lastClickedIdx: React.MutableRefObject<number | null>;
  dropEnabled: boolean;
  onMoveTo: (paths: string[], destDir: string) => Promise<void>;
  onUpload: { mutate: (upload: { file: File; dir: string }) => void };
  hasClipboard: boolean;
  onCopy: (paths: string[]) => void;
  onPaste: () => void;
  onBeforeUpload: (fileName: string) => Promise<boolean>;
  onExtract: (file: File) => void;
}) {
  const { showToast } = useToast();
  // The context menu offers no edit while the server is held; its reads stay.
  const menuCanEdit = canEdit && !held;
  // Each dialog holds the path it acts on, or the folder it creates in, from
  // the click that opened it, so a Back or Forward while it is open does not
  // change its target.
  const [renaming, setRenaming] = useState<string | null>(null);
  const [deleting, setDeleting] = useState<string | null>(null);
  const [mkdirIn, setMkdirIn] = useState<string | null>(null);
  const [moving, setMoving] = useState<string | null>(null);
  const uploadRef = useRef<HTMLInputElement>(null);
  const [contextMenu, setContextMenu] = useState<{
    entry: DirEntry | null;
    x: number;
    y: number;
  } | null>(null);
  // A Back or Forward closes the menu: its items act on the folder shown, and
  // the row it was opened on is not in the next one.
  const [menuDir, setMenuDir] = useState(dir);
  if (menuDir !== dir) {
    setMenuDir(dir);
    setContextMenu(null);
  }

  const remove = useMutation({
    mutationFn: (path: string) =>
      api.delete(
        `${filesBase(communityId, serverId)}?path=${encodeURIComponent(path)}` as never,
      ),
    onSuccess: (_data, path) => {
      showToast(t("files.deleted"), "success");
      setDeleting(null);
      onChanged();
      onTaken([path]);
    },
    onError: (error, path) => {
      setDeleting(null);
      onChangeError(error, () => onTaken([path]));
    },
  });

  const nextDownloadSignal = useDownloadSignals();
  const download = useMutation({
    mutationFn: (entry: DirEntry) => {
      const path = joinPath(dir, entry.name);
      const filename = downloadName(entry.name, entry.kind === "directory");
      // A directory streams as an uncappable zip, so the browser saves it from
      // a minted URL instead of the tab buffering it (#2354).
      return entry.kind === "directory"
        ? saveDirViaGrant(communityId, serverId, path, filename)
        : downloadFile(
            `${apiPath(
              "/api/communities/{community_id}/servers/{server_id}/files/download",
              { community_id: communityId, server_id: serverId },
            )}?path=${encodeURIComponent(path)}`,
            filename,
            nextDownloadSignal(),
          );
    },
    onError: (error) => {
      if (isAbortError(error)) {
        return;
      }
      if (error instanceof DownloadTooLargeError) {
        showToast(
          t("files.error.downloadTooLarge", {
            size: humanizeBytes(error.size),
          }),
          "error",
        );
        return;
      }
      onError(error);
    },
  });

  // Drop-target state: which folder name is currently highlighted.
  const [folderDropTarget, setFolderDropTarget] = useState<string | null>(null);

  const handleDragStart = (e: React.DragEvent, full: string) => {
    if (!dropEnabled) {
      e.preventDefault();
      return;
    }
    // If the dragged item is part of the selection, move all selected items.
    // Otherwise move just the dragged item.
    const paths = selected.has(full) ? Array.from(selected) : [full];
    e.dataTransfer.setData("application/x-file-move", JSON.stringify(paths));
    e.dataTransfer.effectAllowed = "move";
  };

  const handleFolderDragOver = (e: React.DragEvent, entryName: string) => {
    if (
      !dropEnabled ||
      !e.dataTransfer.types.includes("application/x-file-move")
    )
      return;
    e.preventDefault();
    e.stopPropagation();
    setFolderDropTarget(entryName);
  };

  const handleFolderDragLeave = () => setFolderDropTarget(null);

  const handleFolderDrop = (e: React.DragEvent, entry: DirEntry) => {
    e.preventDefault();
    e.stopPropagation();
    setFolderDropTarget(null);
    if (!dropEnabled) return;
    const raw = e.dataTransfer.getData("application/x-file-move");
    if (!raw) return;
    const paths = JSON.parse(raw) as string[];
    const destDir = joinPath(dir, entry.name);
    void onMoveTo(paths, destDir);
  };

  return (
    <>
      {listing.truncated && (
        <div className="notice warn">{t("files.truncated")}</div>
      )}
      {/* Hidden file input for context-menu upload */}
      <input
        ref={uploadRef}
        type="file"
        hidden
        aria-label={t("files.contextMenu.upload")}
        onChange={(e) => {
          const file = e.target.files?.[0];
          if (file !== undefined) {
            if (file.size > MAX_UPLOAD_BYTES) {
              showToast(t("files.error.tooLarge"), "error");
            } else {
              void onBeforeUpload(file.name).then((proceed) => {
                if (proceed) onUpload.mutate({ file, dir });
              });
            }
          }
          e.target.value = "";
        }}
      />
      <ul
        className="file-list"
        onContextMenu={(e) => {
          // Only fire for empty space (not bubbled from a file row).
          if ((e.target as HTMLElement).closest(".file-row")) return;
          e.preventDefault();
          if (contextMenuHasItems(null, menuCanEdit, running)) {
            setContextMenu({ entry: null, x: e.clientX, y: e.clientY });
          }
        }}
      >
        {listing.entries.length === 0 && (
          <li>
            <p className="sub">
              {contextMenuHasItems(null, menuCanEdit, running) ? (
                // An empty folder has no row to focus, so its message is the
                // button that opens the empty-space menu, with Upload file and
                // New folder: Enter, Space, Shift+F10 or the ContextMenu key
                // (#4784).
                <button
                  type="button"
                  className="file-empty-menu"
                  aria-haspopup="menu"
                  onClick={(e) => {
                    const r = e.currentTarget.getBoundingClientRect();
                    setContextMenu({ entry: null, x: r.left, y: r.bottom });
                  }}
                >
                  {t("files.empty")}{" "}
                  <span className="visually-hidden">
                    {t("files.emptyMenuHint")}
                  </span>
                </button>
              ) : (
                t("files.empty")
              )}
            </p>
          </li>
        )}
        {listing.entries.map((entry, idx) => {
          const full = joinPath(dir, entry.name);
          const isDropTarget =
            entry.kind === "directory" && folderDropTarget === entry.name;
          return (
            <li
              key={entry.name}
              className={`file-row${openFile === full ? " active" : ""}${selected.has(full) ? " selected" : ""}${isDropTarget ? " drop-target" : ""}`}
              draggable={dropEnabled}
              onDragStart={(e) => handleDragStart(e, full)}
              onContextMenu={(e) => {
                e.preventDefault();
                e.stopPropagation();
                if (contextMenuHasItems(entry, menuCanEdit, running)) {
                  setContextMenu({ entry, x: e.clientX, y: e.clientY });
                }
              }}
              {...(entry.kind === "directory"
                ? {
                    onDragOver: (e: React.DragEvent) =>
                      handleFolderDragOver(e, entry.name),
                    onDragLeave: handleFolderDragLeave,
                    onDrop: (e: React.DragEvent) => handleFolderDrop(e, entry),
                  }
                : {})}
            >
              {canEdit && openable(entry) && (
                <input
                  type="checkbox"
                  className="file-select"
                  aria-label={entry.name}
                  checked={selected.has(full)}
                  onChange={() => {
                    /* handled by onClick for modifier-key support */
                  }}
                  onClick={(e) => {
                    if (e.shiftKey && lastClickedIdx.current !== null) {
                      const lo = Math.min(lastClickedIdx.current, idx);
                      const hi = Math.max(lastClickedIdx.current, idx);
                      const next = new Set(selected);
                      for (let i = lo; i <= hi; i++) {
                        if (openable(listing.entries[i])) {
                          next.add(joinPath(dir, listing.entries[i].name));
                        }
                      }
                      onSelectionChange(next);
                    } else {
                      const next = new Set(selected);
                      if (next.has(full)) next.delete(full);
                      else next.add(full);
                      onSelectionChange(next);
                    }
                    lastClickedIdx.current = idx;
                  }}
                />
              )}
              {openable(entry) ? (
                <button
                  type="button"
                  className="file-name"
                  title={entry.name}
                  onClick={() => onEnter(entry)}
                >
                  <span aria-hidden="true">
                    {entry.kind === "directory" ? "📁 " : "📄 "}
                  </span>
                  {entry.name}
                </button>
              ) : (
                // A symlink or special file (FIFO, socket, device) of a running
                // server: the Worker refuses to read it, so it is shown as what it
                // is and not offered to open (issue #3359).
                <span
                  className="file-name file-name-special"
                  title={entry.name}
                >
                  <span aria-hidden="true">
                    {entry.kind === "symlink" ? "🔗 " : "⚙️ "}
                  </span>
                  {entry.name}
                  <span className="file-kind">
                    {t(
                      entry.kind === "symlink"
                        ? "files.kind.symlink"
                        : "files.kind.other",
                    )}
                  </span>
                </span>
              )}
            </li>
          );
        })}
      </ul>
      {renaming !== null && (
        <RenameDialog
          path={renaming}
          communityId={communityId}
          serverId={serverId}
          onClose={() => setRenaming(null)}
          onRenamed={(taken) => {
            setRenaming(null);
            onChanged();
            onTaken(taken);
          }}
          onError={(error, taken) => onChangeError(error, () => onTaken(taken))}
        />
      )}
      <SimpleConfirmDialog
        open={deleting !== null}
        title={t("files.delete.dialogTitle")}
        body={t("files.delete.dialogBody")}
        confirmLabel={t("files.delete.confirm")}
        busy={remove.isPending}
        onConfirm={() => deleting !== null && remove.mutate(deleting)}
        onClose={() => setDeleting(null)}
      />
      {mkdirIn !== null && (
        <MkdirDialog
          dir={mkdirIn}
          communityId={communityId}
          serverId={serverId}
          onClose={() => setMkdirIn(null)}
          onCreated={() => {
            setMkdirIn(null);
            onChanged();
          }}
          onError={onError}
        />
      )}
      {moving !== null && (
        <MoveEntryDialog
          dir={parentDir(moving)}
          onClose={() => setMoving(null)}
          onMove={(dest) => {
            setMoving(null);
            void onMoveTo([moving], dest);
          }}
        />
      )}
      {contextMenu !== null &&
        (() => {
          const ctxEntry = contextMenu.entry;
          const isZip =
            ctxEntry !== null &&
            ctxEntry.kind === "file" &&
            ctxEntry.name.endsWith(".zip");
          return (
            <FileContextMenu
              entry={ctxEntry}
              x={contextMenu.x}
              y={contextMenu.y}
              canEdit={menuCanEdit}
              running={running}
              onClose={() => setContextMenu(null)}
              onOpen={
                ctxEntry && openable(ctxEntry)
                  ? () => {
                      setContextMenu(null);
                      onEnter(ctxEntry);
                    }
                  : undefined
              }
              onDownload={
                ctxEntry && openable(ctxEntry)
                  ? () => {
                      setContextMenu(null);
                      download.mutate(ctxEntry);
                    }
                  : undefined
              }
              onRename={
                ctxEntry
                  ? () => {
                      setContextMenu(null);
                      setRenaming(joinPath(dir, ctxEntry.name));
                    }
                  : undefined
              }
              onDelete={
                ctxEntry
                  ? () => {
                      setContextMenu(null);
                      setDeleting(joinPath(dir, ctxEntry.name));
                    }
                  : undefined
              }
              onCopy={
                ctxEntry?.kind === "file"
                  ? () => {
                      setContextMenu(null);
                      onCopy([joinPath(dir, ctxEntry.name)]);
                    }
                  : undefined
              }
              onMoveTo={
                ctxEntry
                  ? () => {
                      setContextMenu(null);
                      setMoving(joinPath(dir, ctxEntry.name));
                    }
                  : undefined
              }
              onUpload={() => {
                setContextMenu(null);
                uploadRef.current?.click();
              }}
              onNewFolder={() => {
                setContextMenu(null);
                setMkdirIn(dir);
              }}
              onPaste={
                hasClipboard
                  ? () => {
                      setContextMenu(null);
                      onPaste();
                    }
                  : undefined
              }
              onExtract={
                isZip
                  ? () => {
                      setContextMenu(null);
                      void (async () => {
                        try {
                          const url = `${apiPath(
                            "/api/communities/{community_id}/servers/{server_id}/files/download",
                            { community_id: communityId, server_id: serverId },
                          )}?path=${encodeURIComponent(joinPath(dir, ctxEntry.name))}`;
                          const blob = await fetchFileBlob(url);
                          const file = new File([blob], ctxEntry.name, {
                            type: "application/zip",
                          });
                          onExtract(file);
                        } catch (error) {
                          if (error instanceof DownloadTooLargeError) {
                            showToast(
                              t("files.error.downloadTooLarge", {
                                size: humanizeBytes(error.size),
                              }),
                              "error",
                            );
                          } else {
                            onError(error);
                          }
                        }
                      })();
                    }
                  : undefined
              }
            />
          );
        })()}
    </>
  );
}

// ── Context menu ────────────────────────────────────────────────────────────

/**
 * Whether FileContextMenu would show any item for `entry` (`null` is empty
 * space); keep in step with its item conditions. A readable entry always has
 * Open; every other item is at-rest only (the download), needs the server at
 * rest and released (the edits: the caller passes `canEdit` false while a
 * stop's Worker still holds it, #4003) or needs a readable file (Copy). So a
 * special row or empty space with no edit to offer (a running or held server,
 * or no file:edit) would be an empty frame, and the menu is not opened at all
 * (issue #3396).
 */
function contextMenuHasItems(
  entry: DirEntry | null,
  canEdit: boolean,
  running: boolean,
): boolean {
  return (canEdit && !running) || (entry !== null && openable(entry));
}

function FileContextMenu({
  entry,
  x,
  y,
  canEdit,
  running,
  onClose,
  onOpen,
  onDownload,
  onRename,
  onDelete,
  onCopy,
  onMoveTo,
  onUpload,
  onNewFolder,
  onPaste,
  onExtract,
}: {
  entry: DirEntry | null;
  x: number;
  y: number;
  canEdit: boolean;
  running: boolean;
  onClose: () => void;
  onOpen?: () => void;
  onDownload?: () => void;
  onRename?: () => void;
  onDelete?: () => void;
  onCopy?: () => void;
  onMoveTo?: () => void;
  onUpload: () => void;
  onNewFolder: () => void;
  onPaste?: () => void;
  onExtract?: () => void;
}) {
  const menuRef = useRef<HTMLDivElement>(null);
  const [position, setPosition] = useState({ top: y, left: x });

  // The menu is fixed at the pointer, or where Shift+F10 puts it, so before
  // paint it is moved back inside the window: up when it would pass the bottom
  // edge, left when it would pass the right one, and to the top when it is
  // taller than the window, where it scrolls (#5015). The bounds are the
  // window less its scrollbars, which a fixed element must not slide under.
  // A toast shows over the menu (WEBUI_SPEC.md 7.4), so a menu in line with
  // the toast stack ends above the stack, as it does above the bottom edge
  // (#5027). An empty stack has no height.
  useLayoutEffect(() => {
    const menu = menuRef.current;
    if (menu === null) return;
    const { clientWidth, clientHeight } = document.documentElement;
    const left =
      x + clampPopoverOffset(x, menu.offsetWidth, clientWidth, VIEWPORT_MARGIN);
    const toasts = getToastZone()?.getBoundingClientRect();
    const bottom =
      toasts !== undefined &&
      toasts.height > 0 &&
      left < toasts.right &&
      left + menu.offsetWidth > toasts.left
        ? toasts.top
        : clientHeight;
    setPosition({
      top:
        y + clampPopoverOffset(y, menu.offsetHeight, bottom, VIEWPORT_MARGIN),
      left,
    });
  }, [x, y]);

  useEffect(() => {
    const handleClick = (e: MouseEvent) => {
      if (menuRef.current && !menuRef.current.contains(e.target as Node)) {
        onClose();
      }
    };
    const handleKey = (e: KeyboardEvent) => {
      // Escape under an open modal closes the modal, not this menu (#3920).
      // One that cancels an IME conversion is the IME's (#3993).
      if (e.key === "Escape" && topmostDialog() === null && !isComposing(e)) {
        e.stopImmediatePropagation();
        onClose();
      }
    };
    document.addEventListener("mousedown", handleClick);
    // Use capture phase so this fires before the parent's bubble-phase
    // keydown handler (registered earlier on document). Without this,
    // the parent's Escape handler clears selection before
    // stopImmediatePropagation can prevent it.
    document.addEventListener("keydown", handleKey, true);
    return () => {
      document.removeEventListener("mousedown", handleClick);
      document.removeEventListener("keydown", handleKey, true);
    };
  }, [onClose]);

  return (
    <div
      ref={menuRef}
      className="file-context-menu"
      style={position}
      role="menu"
    >
      {entry !== null && onOpen && (
        <button type="button" role="menuitem" onClick={onOpen}>
          {t("files.contextMenu.open")}
        </button>
      )}
      {entry !== null && !running && onDownload && (
        <button type="button" role="menuitem" onClick={onDownload}>
          {entry.kind === "directory"
            ? t("files.contextMenu.downloadZip")
            : t("files.contextMenu.download")}
        </button>
      )}
      {entry !== null && canEdit && !running && onRename && (
        <button type="button" role="menuitem" onClick={onRename}>
          {t("files.contextMenu.rename")}
        </button>
      )}
      {entry !== null && onCopy && (
        <button type="button" role="menuitem" onClick={onCopy}>
          {t("files.contextMenu.copy")}
        </button>
      )}
      {entry !== null && canEdit && !running && onMoveTo && (
        <button type="button" role="menuitem" onClick={onMoveTo}>
          {t("files.contextMenu.moveTo")}
        </button>
      )}
      {entry !== null && canEdit && !running && onDelete && (
        <button
          type="button"
          role="menuitem"
          className="danger"
          onClick={onDelete}
        >
          {t("files.contextMenu.delete")}
        </button>
      )}
      {canEdit && !running && onExtract && (
        <button type="button" role="menuitem" onClick={onExtract}>
          {t("files.contextMenu.extractHere")}
        </button>
      )}
      {canEdit && !running && (
        <button type="button" role="menuitem" onClick={onUpload}>
          {t("files.contextMenu.upload")}
        </button>
      )}
      {canEdit && !running && (
        <button type="button" role="menuitem" onClick={onNewFolder}>
          {t("files.contextMenu.newFolder")}
        </button>
      )}
      {canEdit && !running && onPaste && (
        <button type="button" role="menuitem" onClick={onPaste}>
          {t("files.contextMenu.paste")}
        </button>
      )}
    </div>
  );
}

// ── Viewer / editor ──────────────────────────────────────────────────────────

/** Format a byte count into a human-readable string (B/KB/MB/GB). */
function formatSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  if (bytes < 1024 * 1024 * 1024)
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  return `${(bytes / (1024 * 1024 * 1024)).toFixed(1)} GB`;
}

function Viewer({
  path,
  communityId,
  serverId,
  mcVersion,
  canEdit,
  can,
  running,
  held,
  heldReason,
  fileSize,
  onClose,
  onDelete,
  onError,
  onChangeError,
  onDraftChange,
}: {
  path: string;
  communityId: string;
  serverId: string;
  mcVersion: string;
  canEdit: boolean;
  can: Can;
  running: boolean;
  /** At rest, but the stop's Worker still holds the server: Save and Delete
   * are held. */
  held: boolean;
  /** Why it is held, shown beside a held control. */
  heldReason: TranslationKey;
  fileSize?: number;
  onClose: () => void;
  /** Asks to delete the open file. */
  onDelete: () => void;
  onError: (error: unknown) => void;
  /** A failed rollback: it may have landed (#3317). */
  onChangeError: (error: unknown, refresh?: () => void) => void;
  onDraftChange: (hasDraft: boolean) => void;
}) {
  const { showToast } = useToast();
  const onForbidden = useOnForbidden();
  const queryClient = useQueryClient();
  const nextDownloadSignal = useDownloadSignal();
  // `null` until the user edits, so an untouched view always reflects the
  // server's content even after a save invalidates and refetches it.
  const [draft, setDraft] = useState<string | null>(null);
  useEffect(() => {
    onDraftChange(draft !== null);
  }, [draft, onDraftChange]);
  const [historyOpen, setHistoryOpen] = useState(false);
  const heldId = useId();

  const canHistory = can("file:history", { serverId });

  const contentKey = ["files", "content", communityId, serverId, path];
  const content = useQuery({
    queryKey: contentKey,
    queryFn: ({ signal }) =>
      api.get(
        `${filesBase(communityId, serverId)}?path=${encodeURIComponent(path)}` as never,
        { signal },
      ) as Promise<FileContent>,
  });
  // While a rollback of the file is in flight, the text in view is the one it
  // replaces, so no viewer of the file takes typing or a Save (#5117). This
  // includes one reopened since the rollback started: its draft is out of the
  // rollback's reach, so it gets none.
  const rollingBack =
    useIsMutating({
      mutationKey: rollbackKey(communityId, serverId, path),
    }) > 0;

  const save = useMutation({
    mutationKey: saveKey(communityId, serverId, path),
    // Written back in the charset the file was read in (issue #2851).
    mutationFn: async ({ text, charset }: DecodedText) => {
      const content_base64 = encodeTextBase64(text, charset);
      await api.put(
        `${filesBase(communityId, serverId)}?path=${encodeURIComponent(path)}` as never,
        { body: JSON.stringify({ content_base64 }) },
      );
      return content_base64;
    },
    onSuccess: (content_base64, { text }) => {
      showToast(t("files.saved"), "success");
      // The saved bytes replace the cached ones before the draft goes, so the
      // editor never falls back to the old text during the refetch (#4295).
      queryClient.setQueryData<FileContent>(
        contentKey,
        (old) => old && { ...old, content_base64 },
      );
      queryClient.invalidateQueries({ queryKey: contentKey });
      // Text typed since the click on Save is a new draft: keep it.
      setDraft((current) => (current === text ? null : current));
    },
    // A save has one message of its own (issue #3973); every other failure is
    // the tab's to present.
    onError: (error) => {
      const presentation = fileSaveErrorPresentation(error);
      if (presentation === undefined) {
        onError(error);
        return;
      }
      showToast(t(presentation.key), "error");
    },
  });

  const contentState = classifyQueryResult(content);
  // A refetch that answers 404 says the file is gone, whoever deleted it: the
  // cached content is not shown, nor offered to a Save that would recreate it
  // (#4383). A draft keeps the editor, so typed text stays in view.
  const contentGone =
    draft === null &&
    content.error instanceof ApiError &&
    content.error.status === 404;
  // A read refused for its size, the first or a refetch, says the file is over
  // the 4 MiB the API reads (#5044). The head stays, for its Download, History
  // and Delete, and the cached content, from before a rollback to a version
  // over 4 MiB say, is neither shown nor offered to a Save. A draft keeps the
  // editor, as for a file gone. A refetch of a read that left no data forgets
  // its error, so the last settled read's verdict is kept: the head and an
  // open History drawer stay through a rollback or a focus refetch.
  const refusedForSize =
    content.error instanceof ApiError && content.error.status === 413;
  const [settledTooLarge, setSettledTooLarge] = useState(refusedForSize);
  if (contentState.kind !== "pending" && refusedForSize !== settledTooLarge) {
    setSettledTooLarge(refusedForSize);
  }
  const contentTooLarge =
    draft === null &&
    (contentState.kind === "pending" ? settledTooLarge : refusedForSize);

  // A 403 read means the cached capabilities are stale (#3361).
  useEffect(() => {
    if (content.isError) {
      onForbidden(content.error);
    }
  }, [content.isError, content.error, onForbidden]);

  // Whether a read has put the file's content in view. A rollback drops the
  // cached content, so the read after it is pending again (#5117): the head,
  // and an open History drawer, stay through it.
  const [shown, setShown] = useState(false);
  if (contentState.kind === "data" && !shown) {
    setShown(true);
  }

  if (contentState.kind === "pending" && !contentTooLarge && !shown) {
    return <p className="sub">{t("files.loading")}</p>;
  }
  // Error when there is nothing to show (initial load failed) or the file is
  // gone. Any other failed background refetch retains `data`, so the cached
  // content keeps rendering through transient API blips (#1805).
  // The head keeps the path and the close, so a pane opened on a file that is
  // not there, from a stale search hit say, still says which file and closes.
  if (!contentTooLarge && (contentState.kind === "error" || contentGone)) {
    const presentation = fileReadErrorPresentation(content.error, running);
    return (
      <>
        <div className="file-viewer-head">
          <span className="path">/{path}</span>
          <span className="file-viewer-actions">
            <button
              type="button"
              className="btn sm ghost"
              onClick={onClose}
              aria-label={t("files.closeViewer")}
            >
              {"✕"}
            </button>
          </span>
        </div>
        <p className="field-error">
          {t(presentation.key, presentation.params)}
        </p>
      </>
    );
  }

  // The current file's content (base64), or `null` when it is too large or
  // read again after a rollback.
  const current =
    contentState.kind === "data" && !contentTooLarge
      ? contentState.data.content_base64
      : null;
  const decoded =
    current !== null && isProbablyText(current)
      ? decodeBase64Text(current, { path, mcVersion })
      : null;
  const isText = decoded !== null;
  const downloadName = path.split("/").at(-1) ?? path;

  return (
    <>
      <div className="file-viewer-head">
        <span className="path">/{path}</span>
        <span className="file-viewer-actions">
          <button
            type="button"
            className="btn sm"
            disabled={running}
            title={running ? t("files.error.notStopped") : undefined}
            onClick={() =>
              void downloadFile(
                `${apiPath(
                  "/api/communities/{community_id}/servers/{server_id}/files/download",
                  { community_id: communityId, server_id: serverId },
                )}?path=${encodeURIComponent(path)}`,
                downloadName,
                nextDownloadSignal(),
              ).catch((error) => {
                if (isAbortError(error)) {
                  return;
                }
                if (error instanceof DownloadTooLargeError) {
                  showToast(
                    t("files.error.downloadTooLarge", {
                      size: humanizeBytes(error.size),
                    }),
                    "error",
                  );
                } else {
                  onError(error);
                }
              })
            }
          >
            {t("files.download")}
          </button>
          {canHistory && (
            <button
              type="button"
              className="btn sm ghost"
              onClick={() => setHistoryOpen(true)}
            >
              {t("files.history")}
            </button>
          )}
          {isText && canEdit && (
            <button
              type="button"
              className="btn sm primary"
              disabled={draft === null || save.isPending || held || rollingBack}
              aria-describedby={held ? heldId : undefined}
              onClick={() =>
                draft !== null &&
                save.mutate({ text: draft, charset: decoded.charset })
              }
            >
              {t("files.save")}
            </button>
          )}
          {canEdit && (
            <button
              type="button"
              className="btn sm danger"
              disabled={running || held}
              title={
                held
                  ? t(heldReason)
                  : running
                    ? t("files.error.notStopped")
                    : undefined
              }
              onClick={onDelete}
            >
              {t("files.delete")}
            </button>
          )}
          <button
            type="button"
            className="btn sm ghost"
            onClick={onClose}
            aria-label={t("files.closeViewer")}
          >
            {"✕"}
          </button>
        </span>
      </div>
      {historyOpen && (
        <HistoryDrawer
          path={path}
          communityId={communityId}
          serverId={serverId}
          mcVersion={mcVersion}
          currentContent={
            current === null && !contentTooLarge ? undefined : current
          }
          canRollback={can("file:rollback", { serverId })}
          running={running}
          held={held}
          heldReason={heldReason}
          onClose={() => setHistoryOpen(false)}
          onRolledBack={(versionId) => {
            // A version's text the drawer read, for a preview or a diff, is
            // known: it replaces the cached one before the draft goes, as a
            // save's does (#4097). Any other version drops the cached text,
            // which is from before the rollback: the viewer, this one or one
            // reopened, waits for the read and shows its text or its error.
            // A viewer reopened while the rollback was in flight took no
            // typing, so it holds no draft. No text from before the rollback
            // is offered to a Save (#5117).
            const restored = queryClient.getQueryData<FileContent>(
              versionContentKey(communityId, serverId, path, versionId),
            );
            if (restored !== undefined) {
              queryClient.setQueryData(contentKey, restored);
              queryClient.invalidateQueries({ queryKey: contentKey });
            } else {
              queryClient.resetQueries({ queryKey: contentKey });
            }
            setDraft(null);
          }}
          onChangeError={(error, refresh) =>
            // It may have landed: read the file again, as a success does. A
            // draft stays, since it may not have.
            onChangeError(error, () => {
              refresh?.();
              queryClient.invalidateQueries({ queryKey: contentKey });
            })
          }
        />
      )}
      {current === null ? (
        contentTooLarge ? (
          <p className="field-error">
            {t(fileTooLargePresentation(running).key)}
          </p>
        ) : (
          <p className="sub">{t("files.loading")}</p>
        )
      ) : isText ? (
        <>
          {running && canEdit && (
            <p className="field-hint">{t("files.runningNotice")}</p>
          )}
          {held && canEdit && (
            <p className="field-hint" id={heldId}>
              {t(heldReason)}
            </p>
          )}
          <textarea
            className="file-editor"
            spellCheck={false}
            readOnly={!canEdit || rollingBack}
            aria-label={t("files.editorLabel")}
            value={draft ?? decoded.text}
            onChange={rollingBack ? undefined : (e) => setDraft(e.target.value)}
          />
        </>
      ) : (
        <>
          <p className="sub">{t("files.cannotPreview")}</p>
          {fileSize !== undefined && (
            <p className="sub">
              {t("files.fileSize", { size: formatSize(fileSize) })}
            </p>
          )}
        </>
      )}
    </>
  );
}

// ── History drawer + rollback ────────────────────────────────────────────────

function versionContentKey(
  communityId: string,
  serverId: string,
  path: string,
  versionId: string | null,
) {
  return ["files", "version", communityId, serverId, path, versionId];
}

/** The key of a file's rollback, which its viewers wait on (#5117). */
function rollbackKey(communityId: string, serverId: string, path: string) {
  return ["files", "rollback", communityId, serverId, path];
}

/** The key of a file's save, which its rollback waits on (#5117). */
function saveKey(communityId: string, serverId: string, path: string) {
  return ["files", "save", communityId, serverId, path];
}

/** One version's content read, shared by the preview and the diff view. */
function versionContentQuery(
  communityId: string,
  serverId: string,
  path: string,
  versionId: string | null,
) {
  return {
    queryKey: versionContentKey(communityId, serverId, path, versionId),
    queryFn: ({ signal }: { signal: AbortSignal }) =>
      api.get(
        `${filesBase(communityId, serverId)}/version?path=${encodeURIComponent(path)}&version_id=${encodeURIComponent(versionId ?? "")}` as never,
        { signal },
      ) as Promise<FileContent>,
  };
}

/** One change in the History drawer: a version and what replaced it. */
interface FileChange {
  /** The content from just before the change. */
  before: FileVersion;
  /** The next newer version, or `null` for the newest: then the current file. */
  after: FileVersion | null;
  /**
   * The current file's content (base64) when the change was opened, or `null`
   * when it is too large to read (#5044).
   */
  current: string | null;
}

/** The most diff lines the view renders; the rest are counted. */
const MAX_DIFF_LINES = 1000;

/**
 * A change's line diff as text (#4989): a unified diff, each line prefixed
 * `+`, `-` or a space, so colour is not the only signal.
 */
function DiffLines({ hunks }: { hunks: StructuredPatchHunk[] }) {
  const lines = hunks.flatMap((hunk) => [
    `@@ -${hunk.oldStart},${hunk.oldLines} +${hunk.newStart},${hunk.newLines} @@`,
    ...hunk.lines,
  ]);
  return (
    <>
      <pre className="file-diff">
        {lines.slice(0, MAX_DIFF_LINES).map((line, index) => (
          <span
            // biome-ignore lint/suspicious/noArrayIndexKey: lines are positional and can repeat
            key={index}
            className={
              line.startsWith("+")
                ? "file-diff-add"
                : line.startsWith("-")
                  ? "file-diff-del"
                  : line.startsWith("@@")
                    ? "file-diff-hunk"
                    : undefined
            }
          >
            {line.startsWith("\\")
              ? `\\ ${t("files.history.diff.noNewline")}`
              : line}
            {"\n"}
          </span>
        ))}
      </pre>
      {lines.length > MAX_DIFF_LINES && (
        <p className="sub">
          {t("files.history.diff.more", {
            count: lines.length - MAX_DIFF_LINES,
          })}
        </p>
      )}
    </>
  );
}

/**
 * What one change did to the file (#4989), from its version to the next newer
 * one or the current file. The sizes are checked before any read: a side over
 * the edit cap is neither read nor compared.
 */
function ChangeDiff({
  change,
  path,
  communityId,
  serverId,
  mcVersion,
  onClose,
}: {
  change: FileChange;
  path: string;
  communityId: string;
  serverId: string;
  mcVersion: string;
  onClose: () => void;
}) {
  const { before, after, current } = change;
  const beforeSize = before.size;
  // A current file too large to read is over the cap, of no size known here.
  const afterSize =
    after !== null
      ? after.size
      : current !== null
        ? base64ByteLength(current)
        : null;
  const oversized =
    beforeSize > MAX_EDIT_BYTES ||
    afterSize === null ||
    afterSize > MAX_EDIT_BYTES;
  const beforeRead = useQuery({
    ...versionContentQuery(communityId, serverId, path, before.version_id),
    enabled: !oversized,
  });
  const afterRead = useQuery({
    ...versionContentQuery(
      communityId,
      serverId,
      path,
      after?.version_id ?? null,
    ),
    enabled: !oversized && after !== null,
  });
  const beforeContent = beforeRead.data?.content_base64;
  const afterContent =
    after === null ? (current ?? undefined) : afterRead.data?.content_base64;
  // A read the API refused for its size is too large as well (#5044).
  const tooLarge =
    oversized ||
    [beforeRead.error, afterRead.error].some(
      (error) => error instanceof ApiError && error.status === 413,
    );
  const failed =
    (beforeContent === undefined && beforeRead.isError) ||
    (afterContent === undefined && afterRead.isError);

  const [diff, setDiff] = useState<FileDiff | null>(null);
  useEffect(() => {
    if (beforeContent === undefined || afterContent === undefined) {
      return;
    }
    // Run after the next frame, so "Comparing…" paints before the diff,
    // bounded by its edit length, holds the main thread.
    let timer: ReturnType<typeof setTimeout> | undefined;
    const frame = requestAnimationFrame(() => {
      timer = setTimeout(() =>
        setDiff(
          diffFileContents(beforeContent, afterContent, { path, mcVersion }),
        ),
      );
    });
    return () => {
      cancelAnimationFrame(frame);
      clearTimeout(timer);
    };
  }, [beforeContent, afterContent, path, mcVersion]);

  const sizes = afterSize !== null && (
    <p className="sub">
      {t("files.history.diff.sizes", {
        before: humanizeBytes(beforeSize),
        after: humanizeBytes(afterSize),
      })}
    </p>
  );
  const from = versionDate(before.version_id).toLocaleString();
  return (
    <Modal
      open
      title={
        after === null
          ? t("files.history.diff.titleToCurrent", { from })
          : t("files.history.diff.titleToVersion", {
              from,
              to: versionDate(after.version_id).toLocaleString(),
            })
      }
      onClose={onClose}
      footer={
        <button type="button" className="btn ghost" onClick={onClose}>
          {t("files.history.diff.close")}
        </button>
      }
    >
      <p className="field-hint">{t("files.history.diff.scope")}</p>
      {tooLarge ? (
        <>
          <p className="sub">
            {t("files.history.diff.tooLarge", {
              limit: humanizeBytes(MAX_EDIT_BYTES),
            })}
          </p>
          {sizes}
        </>
      ) : failed ? (
        <p className="field-error">{t("files.history.diff.error")}</p>
      ) : diff === null ? (
        <p className="sub">{t("files.history.diff.loading")}</p>
      ) : diff.kind === "binary" ? (
        <>
          <p className="sub">{t("files.history.diff.binary")}</p>
          {sizes}
        </>
      ) : diff.kind === "tooDifferent" ? (
        <p className="sub">{t("files.history.diff.tooDifferent")}</p>
      ) : diff.kind === "bytesOnly" ? (
        <>
          <p className="sub">{t("files.history.diff.bytesOnly")}</p>
          {sizes}
        </>
      ) : diff.hunks.length === 0 ? (
        <p className="sub">{t("files.history.diff.identical")}</p>
      ) : (
        <DiffLines hunks={diff.hunks} />
      )}
    </Modal>
  );
}

/**
 * Who changed the file away from a version, and how (#4989): the username, or
 * the shortened id of a user who no longer exists, and the operation's audit
 * label. A version with no recorded origin says so.
 */
function ChangeOrigin({ version }: { version: FileVersion }) {
  if (version.operation === null) {
    return (
      <span className="sub files-history-origin">
        {t("files.history.notRecorded")}
      </span>
    );
  }
  const author =
    version.changed_by_username ??
    (version.changed_by !== null ? shortId(version.changed_by) : null);
  return (
    <span className="files-history-origin">
      {author !== null && (
        <span title={version.changed_by ?? undefined}>{author}</span>
      )}
      <span className="badge">{operationLabel(version.operation)}</span>
    </span>
  );
}

function HistoryDrawer({
  path,
  communityId,
  serverId,
  mcVersion,
  currentContent,
  canRollback,
  running,
  held,
  heldReason,
  onClose,
  onRolledBack,
  onChangeError,
}: {
  path: string;
  communityId: string;
  serverId: string;
  mcVersion: string;
  /**
   * The current file's content (base64): the newest change's other side, or
   * `null` when it is too large to read (#5044), or `undefined` while it is
   * read again after a rollback (#5117).
   */
  currentContent: string | null | undefined;
  canRollback: boolean;
  /** Not at rest: a rollback republishes the at-rest copy, so none (#4147). */
  running: boolean;
  /** At rest, but the stop's Worker still holds the server: no rollback. */
  held: boolean;
  /** Why it is held, shown beside the held confirm. */
  heldReason: TranslationKey;
  onClose: () => void;
  onRolledBack: (versionId: string) => void;
  onChangeError: (error: unknown, refresh?: () => void) => void;
}) {
  const { showToast } = useToast();
  const queryClient = useQueryClient();
  const [confirming, setConfirming] = useState<string | null>(null);
  // The version selected for a read-only content preview, or `null` when the
  // preview is closed. Keyed query fetches only while a version is selected.
  const [previewing, setPreviewing] = useState<string | null>(null);
  // The change whose diff is open, or `null` when none is.
  const [comparing, setComparing] = useState<FileChange | null>(null);
  // Why the confirm is held, if it is: the rollback's own words while the
  // server is not at rest (#4147), the release reason while it is held.
  const refusalReason: TranslationKey | null = running
    ? "files.error.rollbackServerMustBeStopped"
    : held
      ? heldReason
      : null;
  const refusalId = useId();
  // A rollback of the file in flight, from this drawer or one closed since,
  // holds the confirm, and so does a save in flight: one that answered after
  // the rollback would put the text from before it back (#5117).
  const busy =
    useIsMutating({ mutationKey: rollbackKey(communityId, serverId, path) }) +
      useIsMutating({ mutationKey: saveKey(communityId, serverId, path) }) >
    0;

  const historyKey = ["files", "history", communityId, serverId, path];
  const history = useQuery({
    queryKey: historyKey,
    queryFn: ({ signal }) =>
      api.get(
        `${filesBase(communityId, serverId)}/history?path=${encodeURIComponent(path)}` as never,
        { signal },
      ) as Promise<FileVersions>,
  });

  const preview = useQuery({
    ...versionContentQuery(communityId, serverId, path, previewing),
    enabled: previewing !== null,
  });
  const historyState = classifyQueryResult(history);
  const previewState = classifyQueryResult(preview);

  const rollback = useMutation({
    mutationKey: rollbackKey(communityId, serverId, path),
    mutationFn: (versionId: string) =>
      api.post(
        `${filesBase(communityId, serverId)}/rollback?path=${encodeURIComponent(path)}` as never,
        { body: JSON.stringify({ version_id: versionId }) },
      ),
    onSuccess: (_data, versionId) => {
      showToast(t("files.rolledBack"), "success");
      // The rolled-over current is itself retained, so refresh the list too.
      queryClient.invalidateQueries({ queryKey: historyKey });
      onRolledBack(versionId);
      setConfirming(null);
    },
    onError: (error) => {
      setConfirming(null);
      const presentation = fileRollbackErrorPresentation(error);
      if (presentation === undefined) {
        // One that landed retained the file it replaced: fetch the history too.
        onChangeError(error, () =>
          queryClient.invalidateQueries({ queryKey: historyKey }),
        );
        return;
      }
      showToast(t(presentation.key), "error");
    },
  });

  return (
    <Modal
      open
      title={t("files.history.title")}
      onClose={onClose}
      footer={
        <button type="button" className="btn ghost" onClick={onClose}>
          {t("files.history.close")}
        </button>
      }
    >
      <p className="field-hint">{t("files.history.hint")}</p>
      {historyState.kind === "pending" ? (
        <p className="sub">{t("files.history.loading")}</p>
      ) : /* Error only when there is nothing to show (initial load
           failed). A failed background refetch retains `data`, so the
           cached history keeps rendering through transient blips
           (#1805). */
      historyState.kind === "error" ? (
        <p className="field-error">{t("files.history.error")}</p>
      ) : historyState.data.versions.length === 0 ? (
        <p className="sub">{t("files.history.empty")}</p>
      ) : (
        <ul className="files-history-list">
          {historyState.data.versions.map((version, index, versions) => (
            <li key={version.version_id} className="files-history-row">
              <button
                type="button"
                className="link files-history-date"
                onClick={() => setPreviewing(version.version_id)}
              >
                {versionDate(version.version_id).toLocaleString()}
              </button>
              <ChangeOrigin version={version} />
              <button
                type="button"
                className="btn sm ghost"
                disabled={index === 0 && currentContent === undefined}
                onClick={() =>
                  // Newest first: the next newer version is the row above.
                  setComparing({
                    before: version,
                    after: index === 0 ? null : versions[index - 1],
                    current: currentContent ?? null,
                  })
                }
              >
                {t("files.history.showChanges")}
              </button>
              {canRollback && (
                <button
                  type="button"
                  className="btn sm ghost"
                  onClick={() => setConfirming(version.version_id)}
                >
                  {t("files.history.rollback")}
                </button>
              )}
            </li>
          ))}
        </ul>
      )}
      {confirming !== null && (
        <Modal
          open
          title={t("files.rollback.dialogTitle")}
          onClose={() => setConfirming(null)}
          footer={
            <>
              <button
                type="button"
                className="btn ghost"
                onClick={() => setConfirming(null)}
              >
                {t("common.cancel")}
              </button>
              <button
                type="button"
                className="btn danger"
                disabled={busy || refusalReason !== null}
                aria-describedby={
                  refusalReason !== null ? refusalId : undefined
                }
                onClick={() => rollback.mutate(confirming)}
              >
                {t("files.rollback.confirm")}
              </button>
            </>
          }
        >
          <p>{t("files.rollback.dialogBody")}</p>
          <p className="files-history-date">
            {versionDate(confirming).toLocaleString()}
          </p>
          {refusalReason !== null && (
            <p className="field-hint" id={refusalId}>
              {t(refusalReason)}
            </p>
          )}
        </Modal>
      )}
      {previewing !== null && (
        <Modal
          open
          title={t("files.history.preview.title")}
          onClose={() => setPreviewing(null)}
          footer={
            <button
              type="button"
              className="btn ghost"
              onClick={() => setPreviewing(null)}
            >
              {t("files.history.preview.close")}
            </button>
          }
        >
          <p className="files-history-date">
            {versionDate(previewing).toLocaleString()}
          </p>
          {previewState.kind === "pending" ? (
            <p className="sub">{t("files.history.preview.loading")}</p>
          ) : /* Error only when there is nothing to show (initial load
               failed). A failed background refetch retains `data`, so
               the cached preview keeps rendering through transient
               blips (#1805). */
          previewState.kind === "error" ? (
            <p className="field-error">
              {t(fileVersionReadErrorPresentation(preview.error).key)}
            </p>
          ) : isProbablyText(previewState.data.content_base64) ? (
            <textarea
              className="file-editor"
              spellCheck={false}
              readOnly
              aria-label={t("files.editorLabel")}
              value={
                decodeBase64Text(previewState.data.content_base64, {
                  path,
                  mcVersion,
                }).text
              }
            />
          ) : (
            <p className="sub">{t("files.history.preview.binary")}</p>
          )}
        </Modal>
      )}
      {comparing !== null && (
        <ChangeDiff
          change={comparing}
          path={path}
          communityId={communityId}
          serverId={serverId}
          mcVersion={mcVersion}
          onClose={() => setComparing(null)}
        />
      )}
    </Modal>
  );
}

// ── Toolbar: select all + bulk operations ───────────────────────────────────

function Toolbar({
  communityId,
  serverId,
  canEdit,
  maxBulkDownloadBytes,
  running,
  held,
  heldReason,
  onChanged,
  onTaken,
  onError,
  onChangeError,
  selected,
  dir,
  entries,
  totalCount,
  onSelectAll,
  onDeselectAll,
  onClearSelection,
}: {
  communityId: string;
  serverId: string;
  canEdit: boolean;
  maxBulkDownloadBytes: number;
  running: boolean;
  /** At rest, but the stop's Worker still holds the server: no bulk edit. */
  held: boolean;
  /** Why it is held, the held bulk edits' tooltip. */
  heldReason: TranslationKey;
  onChanged: () => void;
  /** These paths were deleted or moved: they leave the selection, and the
   * open file closes if among them. */
  onTaken: (paths: string[]) => void;
  onError: (error: unknown) => void;
  /** A failed bulk delete or move: it may have landed (#3317). */
  onChangeError: (error: unknown) => void;
  selected: Set<string>;
  dir: string;
  entries: DirEntry[];
  totalCount: number;
  onSelectAll: () => void;
  onDeselectAll: () => void;
  onClearSelection: () => void;
}) {
  const { showToast } = useToast();
  const nextDownloadSignal = useDownloadSignal();
  // The selection a bulk delete or move acts on, held from the click that
  // opened its dialog: a Back or Forward while it is open clears the
  // selection, and does not change what the dialog acts on.
  const [bulkDeleting, setBulkDeleting] = useState<string[] | null>(null);
  const [bulkMoving, setBulkMoving] = useState<string[] | null>(null);
  const [bulkBusy, setBulkBusy] = useState(false);
  const [bulkProgress, setBulkProgress] = useState<string | null>(null);

  const bulkDelete = async (paths: string[]) => {
    const total = paths.length;
    setBulkDeleting(null);
    setBulkBusy(true);
    let done = 0;
    let failed = 0;
    let mayHaveLanded: unknown;
    // Deleted, or may have been: the open file closes if among them.
    const taken: string[] = [];
    for (const path of paths) {
      setBulkProgress(t("files.bulk.delete.progress", { done, total }));
      try {
        await api.delete(
          `${filesBase(communityId, serverId)}?path=${encodeURIComponent(path)}` as never,
        );
        done += 1;
        taken.push(path);
      } catch (error) {
        failed += 1;
        if (onForbiddenCheck(error)) break;
        if (fileChangeErrorPresentation(error) !== undefined) {
          mayHaveLanded ??= error;
          taken.push(path);
        }
      }
    }
    setBulkBusy(false);
    setBulkProgress(null);
    if (failed === 0) {
      showToast(t("files.bulk.delete.done", { done }), "success");
    } else {
      showToast(
        t("files.bulk.delete.partial", { done, total, failed }),
        "error",
      );
    }
    // Once, however many failed that way.
    if (mayHaveLanded !== undefined) onChangeError(mayHaveLanded);
    onClearSelection();
    onChanged();
    onTaken(taken);
  };

  const bulkDownload = async () => {
    // A symlink or special file has nothing to download (the read refuses it).
    // Such rows are not selectable; they are left out here all the same.
    const special = new Set(
      entries.filter((e) => !openable(e)).map((e) => joinPath(dir, e.name)),
    );
    const paths = Array.from(selected).filter((p) => !special.has(p));
    const total = paths.length;
    if (total === 0) return;

    // Pre-check: sum the sizes of selected files from the listing. Directories
    // are excluded because the API expands them server-side; their `size` field
    // is 0 in the listing so they don't contribute to the sum.
    const sizeByPath = new Map(
      entries.map((e) => [joinPath(dir, e.name), e.size]),
    );
    const dirPaths = new Set(
      entries
        .filter((e) => e.kind === "directory")
        .map((e) => joinPath(dir, e.name)),
    );
    const totalBytes = paths.reduce(
      (sum, p) => sum + (sizeByPath.get(p) ?? 0),
      0,
    );
    if (totalBytes > MAX_DOWNLOAD_BYTES) {
      showToast(
        t("files.bulk.download.tooLarge", { size: humanizeBytes(totalBytes) }),
        "error",
      );
      return;
    }

    // Single file — download directly, no ZIP wrapper needed.
    if (total === 1) {
      const path = paths[0];
      const base = path.split("/").at(-1) ?? path;
      const isDir = dirPaths.has(path);
      const filename = downloadName(base, isDir);
      setBulkBusy(true);
      try {
        // A directory streams as an uncappable zip, so the browser saves it
        // from a minted URL instead of the tab buffering it (#2354).
        if (isDir) {
          await saveDirViaGrant(communityId, serverId, path, filename);
        } else {
          await downloadFile(
            `${apiPath(
              "/api/communities/{community_id}/servers/{server_id}/files/download",
              { community_id: communityId, server_id: serverId },
            )}?path=${encodeURIComponent(path)}`,
            filename,
            nextDownloadSignal(),
          );
        }
        showToast(t("files.bulk.download.done", { done: 1 }), "success");
      } catch (error) {
        if (isAbortError(error)) {
          // Intentional cancel (new download started or view unmounted).
        } else if (error instanceof DownloadTooLargeError) {
          showToast(
            t("files.error.downloadTooLarge", {
              size: humanizeBytes(error.size),
            }),
            "error",
          );
        } else if (!onForbiddenCheck(error)) {
          showToast(
            t("files.bulk.download.partial", { done: 0, total: 1, failed: 1 }),
            "error",
          );
        }
      }
      setBulkBusy(false);
      return;
    }

    // Multiple files — fetch all, bundle into a single ZIP. The whole
    // operation shares one abort signal so leaving the view stops the loop.
    //
    // A directory's suffixed key can collide with a selected sibling that
    // already bears that exact name (dir `world` next to file `world.zip`):
    // keep the bare path so neither entry overwrites the other. Derived from
    // the selection rather than the accumulated keys so the result does not
    // depend on fetch order.
    const zipKey = (path: string): string => {
      const key = downloadName(path, dirPaths.has(path));
      return key !== path && selected.has(key) ? path : key;
    };
    setBulkBusy(true);
    const signal = nextDownloadSignal();
    const files: Record<string, Uint8Array> = {};
    let done = 0;
    let failed = 0;
    // The pre-check above prices directories at 0 (the listing has no real size
    // for them), so a folder selection always passes it, and #2027's per-fetch
    // cap only bounds each response individually. Cap the bytes actually
    // buffered so N under-cap directories cannot together exhaust browser memory
    // (#2063): each fetch may read only what remains of the cap, so the item
    // that passes it stops mid-read instead of transferring to its end (#3757).
    let fetchedBytes = 0;
    for (const path of paths) {
      setBulkProgress(t("files.bulk.download.progress", { done, total }));
      try {
        const blob = await fetchFileBlob(
          `${apiPath(
            "/api/communities/{community_id}/servers/{server_id}/files/download",
            { community_id: communityId, server_id: serverId },
          )}?path=${encodeURIComponent(path)}`,
          signal,
          maxBulkDownloadBytes - fetchedBytes,
        );
        const buf = new Uint8Array(await blob.arrayBuffer());
        fetchedBytes += buf.byteLength;
        // Use full path as ZIP key to avoid collisions between files with the
        // same basename in different directories.
        files[zipKey(path)] = buf;
        done += 1;
      } catch (error) {
        if (isAbortError(error)) {
          // Intentional cancel (view unmounted): stop fetching, save nothing.
          setBulkBusy(false);
          setBulkProgress(null);
          return;
        }
        if (error instanceof DownloadTooLargeError) {
          // The running total passed the cap. Stop before buffering the rest
          // of the selection, and save nothing: a partial ZIP would be a
          // silent surprise. The toast names no total, which nobody knows.
          showToast(t("files.bulk.download.stopped"), "error");
          setBulkBusy(false);
          setBulkProgress(null);
          return;
        }
        failed += 1;
        if (onForbiddenCheck(error)) break;
      }
    }

    if (done > 0) {
      const zipped = await new Promise<Uint8Array<ArrayBuffer>>(
        (resolve, reject) => {
          zip(files, (err, data) => {
            if (err) reject(err);
            else resolve(data);
          });
        },
      );
      const zipBlob = new Blob([zipped], { type: "application/zip" });
      const url = URL.createObjectURL(zipBlob);
      const a = document.createElement("a");
      a.href = url;
      a.download = "files.zip";
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 0);
    }

    setBulkBusy(false);
    setBulkProgress(null);
    if (failed === 0) {
      showToast(t("files.bulk.download.done", { done }), "success");
    } else {
      showToast(
        t("files.bulk.download.partial", { done, total, failed }),
        "error",
      );
    }
  };

  const bulkMove = async (paths: string[], dest: string) => {
    const total = paths.length;
    setBulkMoving(null);
    setBulkBusy(true);
    let done = 0;
    let failed = 0;
    let mayHaveLanded: unknown;
    // Moved, or may have been: the open file closes if among them.
    const taken: string[] = [];
    for (const path of paths) {
      setBulkProgress(t("files.bulk.move.progress", { done, total }));
      const name = path.split("/").at(-1) ?? path;
      const to = dest === "" ? name : `${dest}/${name}`;
      try {
        await api.post(
          apiPath(
            "/api/communities/{community_id}/servers/{server_id}/files/rename",
            { community_id: communityId, server_id: serverId },
          ),
          { body: JSON.stringify({ from: path, to }) },
        );
        done += 1;
        taken.push(path);
      } catch (error) {
        failed += 1;
        if (onForbiddenCheck(error)) break;
        if (fileChangeErrorPresentation(error) !== undefined) {
          mayHaveLanded ??= error;
          taken.push(path);
        }
      }
    }
    setBulkBusy(false);
    setBulkProgress(null);
    if (failed === 0) {
      showToast(t("files.bulk.move.done", { done }), "success");
    } else {
      showToast(t("files.bulk.move.partial", { done, total, failed }), "error");
    }
    if (mayHaveLanded !== undefined) onChangeError(mayHaveLanded);
    onClearSelection();
    onChanged();
    onTaken(taken);
  };

  /** Check if error is a 403 and route through onForbidden; returns true if so. */
  const onForbiddenCheck = (error: unknown): boolean => {
    if (error instanceof ApiError && error.status === 403) {
      onError(error);
      return true;
    }
    return false;
  };

  if (!canEdit) {
    return null;
  }

  const atRestTooltip = running ? t("files.error.notStopped") : undefined;
  const editTooltip = held ? t(heldReason) : atRestTooltip;
  // A folder has no size in the listing, so a bulk ZIP that holds one cannot
  // be priced before the download starts (#3309, #3757). A lone folder
  // streams through a grant with no cap and needs no notice.
  const folderInZip =
    selected.size > 1 &&
    entries.some(
      (e) => e.kind === "directory" && selected.has(joinPath(dir, e.name)),
    );

  return (
    <>
      <div className="toolbar-row files-toolbar">
        {totalCount > 0 && (
          <>
            <button
              type="button"
              className="btn sm ghost"
              onClick={
                selected.size === totalCount ? onDeselectAll : onSelectAll
              }
            >
              {selected.size === totalCount
                ? t("files.deselectAll")
                : t("files.selectAll")}
            </button>
            {selected.size > 0 && (
              <span className="files-selected-count">
                {t("files.selectedCount", { count: selected.size })}
              </span>
            )}
          </>
        )}
        {selected.size > 0 && (
          <>
            <button
              type="button"
              className="btn sm danger"
              disabled={running || held || bulkBusy}
              title={editTooltip}
              onClick={() => setBulkDeleting(Array.from(selected))}
            >
              {t("files.bulk.delete")}
            </button>
            <button
              type="button"
              className="btn sm"
              disabled={running || bulkBusy}
              title={atRestTooltip}
              onClick={() => void bulkDownload()}
            >
              {t("files.bulk.download")}
            </button>
            <button
              type="button"
              className="btn sm"
              disabled={running || held || bulkBusy}
              title={editTooltip}
              onClick={() => setBulkMoving(Array.from(selected))}
            >
              {t("files.bulk.move")}
            </button>
            {bulkProgress !== null && (
              <span className="bulk-progress">{bulkProgress}</span>
            )}
          </>
        )}
      </div>
      {folderInZip && (
        <p className="files-bulk-note">{t("files.bulk.download.folderNote")}</p>
      )}
      <SimpleConfirmDialog
        open={bulkDeleting !== null}
        title={t("files.bulk.delete.dialogTitle")}
        body={t("files.bulk.delete.dialogBody", {
          count: bulkDeleting?.length ?? 0,
        })}
        confirmLabel={t("files.bulk.delete.confirm")}
        onConfirm={() => bulkDeleting !== null && void bulkDelete(bulkDeleting)}
        onClose={() => setBulkDeleting(null)}
      />
      {bulkMoving !== null && (
        <BulkMoveDialog
          onClose={() => setBulkMoving(null)}
          onMove={(dest) => void bulkMove(bulkMoving, dest)}
        />
      )}
    </>
  );
}

// ── Bulk move dialog ────────────────────────────────────────────────────────

function BulkMoveDialog({
  onClose,
  onMove,
}: {
  onClose: () => void;
  onMove: (dest: string) => void;
}) {
  const [dest, setDest] = useState("");

  return (
    <PromptDialog
      title={t("files.bulk.move.dialogTitle")}
      label={t("files.bulk.move.destLabel")}
      value={dest}
      onChange={setDest}
      confirmLabel={t("files.bulk.move.confirm")}
      onConfirm={() => onMove(dest.trim())}
      onClose={onClose}
    />
  );
}

// ── Single-entry move dialog (context menu) ─────────────────────────────────

function MoveEntryDialog({
  dir,
  onClose,
  onMove,
}: {
  dir: string;
  onClose: () => void;
  onMove: (dest: string) => void;
}) {
  const [dest, setDest] = useState(dir);

  return (
    <PromptDialog
      title={t("files.contextMenu.moveTo")}
      label={t("files.bulk.move.destLabel")}
      value={dest}
      onChange={setDest}
      confirmLabel={t("files.bulk.move.confirm")}
      onConfirm={() => onMove(dest.trim())}
      onClose={onClose}
    />
  );
}

// ── Mkdir / rename prompt dialogs ────────────────────────────────────────────

function MkdirDialog({
  dir,
  communityId,
  serverId,
  onClose,
  onCreated,
  onError,
}: {
  dir: string;
  communityId: string;
  serverId: string;
  onClose: () => void;
  onCreated: () => void;
  onError: (error: unknown) => void;
}) {
  const { showToast } = useToast();
  const [name, setName] = useState("");

  const create = useMutation({
    mutationFn: () =>
      api.post(
        `${apiPath(
          "/api/communities/{community_id}/servers/{server_id}/files/directories",
          { community_id: communityId, server_id: serverId },
        )}?path=${encodeURIComponent(joinPath(dir, name.trim()))}` as never,
      ),
    onSuccess: () => {
      showToast(t("files.folderCreated"), "success");
      onCreated();
    },
    onError: (error) => {
      onClose();
      onError(error);
    },
  });

  return (
    <PromptDialog
      title={t("files.newFolder")}
      label={t("files.folderName")}
      value={name}
      onChange={setName}
      confirmLabel={t("files.create")}
      busy={create.isPending}
      onConfirm={() => create.mutate()}
      onClose={onClose}
    />
  );
}

function RenameDialog({
  path,
  communityId,
  serverId,
  onClose,
  onRenamed,
  onError,
}: {
  /** The entry to rename, a path from the working-set root. */
  path: string;
  communityId: string;
  serverId: string;
  onClose: () => void;
  /** `taken`: the renamed path, or none for a name left as it was. */
  onRenamed: (taken: string[]) => void;
  /** `taken`: what the rename takes if it landed, as for `onRenamed`. */
  onError: (error: unknown, taken: string[]) => void;
}) {
  const { showToast } = useToast();
  const [name, setName] = useState(path.split("/").at(-1) ?? path);

  // A name left as it was renames the path onto itself: the API answers 204
  // and nothing is taken.
  const taken = ({ from, to }: { from: string; to: string }) =>
    from === to ? [] : [from];
  const rename = useMutation({
    mutationFn: (move: { from: string; to: string }) =>
      api.post(
        apiPath(
          "/api/communities/{community_id}/servers/{server_id}/files/rename",
          { community_id: communityId, server_id: serverId },
        ),
        { body: JSON.stringify(move) },
      ),
    onSuccess: (_data, move) => {
      showToast(t("files.renamed"), "success");
      onRenamed(taken(move));
    },
    onError: (error, move) => {
      onClose();
      onError(error, taken(move));
    },
  });

  return (
    <PromptDialog
      title={t("files.rename")}
      label={t("files.newName")}
      value={name}
      onChange={setName}
      confirmLabel={t("files.rename")}
      busy={rename.isPending}
      onConfirm={() =>
        rename.mutate({
          from: path,
          to: joinPath(parentDir(path), name.trim()),
        })
      }
      onClose={onClose}
    />
  );
}

/** A minimal single-text-field modal for mkdir / rename, on the shared Modal. */
function PromptDialog({
  title,
  label,
  value,
  onChange,
  confirmLabel,
  busy,
  onConfirm,
  onClose,
}: {
  title: string;
  label: string;
  value: string;
  onChange: (value: string) => void;
  confirmLabel: string;
  // Disables the confirm button while the create/rename mutation is in flight,
  // so a double-click can't issue a second POST that conflicts (#1591).
  busy?: boolean;
  onConfirm: () => void;
  onClose: () => void;
}) {
  return (
    <Modal
      open
      title={title}
      onClose={onClose}
      footer={
        <>
          <button type="button" className="btn ghost" onClick={onClose}>
            {t("common.cancel")}
          </button>
          <button
            type="button"
            className="btn primary"
            disabled={busy || value.trim().length === 0}
            onClick={onConfirm}
          >
            {confirmLabel}
          </button>
        </>
      }
    >
      <label className="field">
        {label}
        <input
          type="text"
          value={value}
          onChange={(e) => onChange(e.target.value)}
        />
      </label>
    </Modal>
  );
}

// ── Overwrite confirmation dialog ────────────────────────────────────────────

function OverwriteConfirmDialog({
  fileName,
  showApplyAll,
  onOverwrite,
  onSkip,
  onCancel,
}: {
  fileName: string;
  showApplyAll: boolean;
  onOverwrite: (applyAll: boolean) => void;
  onSkip: (applyAll: boolean) => void;
  onCancel: () => void;
}) {
  const [applyAll, setApplyAll] = useState(false);

  return (
    <Modal
      open
      title={t("files.overwrite.title")}
      onClose={onCancel}
      footer={
        <>
          <button type="button" className="btn ghost" onClick={onCancel}>
            {t("common.cancel")}
          </button>
          <button
            type="button"
            className="btn"
            onClick={() => onSkip(applyAll)}
          >
            {t("files.overwrite.skip")}
          </button>
          <button
            type="button"
            className="btn primary"
            onClick={() => onOverwrite(applyAll)}
          >
            {t("files.overwrite.overwrite")}
          </button>
        </>
      }
    >
      <p>{t("files.overwrite.body", { name: fileName })}</p>
      {showApplyAll && (
        <label className="field">
          <input
            type="checkbox"
            checked={applyAll}
            onChange={(e) => setApplyAll(e.target.checked)}
          />
          {t("files.overwrite.applyAll")}
        </label>
      )}
    </Modal>
  );
}
