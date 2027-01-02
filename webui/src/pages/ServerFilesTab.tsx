/**
 * Files tab: two-pane browser and viewer/editor, and the basic file operations
 * (docs/ui/WEBUI_SPEC.md Section 6.6).
 *
 * Permission gating mirrors the API route gates (servers/api/files.py):
 * `file:read` browses/views/downloads/searches, `file:edit` writes/uploads/
 * mkdir/rename/deletes, `file:history` lists versions, `file:rollback` reverts.
 *
 * The typed JSON client has no query-param helper, so the file routes' `?path=`
 * / `?list=` / `?extract=` are appended to the interpolated path as a string and
 * cast to the path type at the call site.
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
  type ReactNode,
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import {
  Link,
  useBlocker,
  useNavigate as useRouterNavigate,
} from "react-router";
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
import { whileSessionLasts } from "../auth/sessionEnd.ts";
import { ActionButton } from "../components/ActionControl.tsx";
import { FieldError, fieldErrorProps } from "../components/FieldError.tsx";
import { isComposing } from "../components/isComposing.ts";
import { getToastZone, Modal, topmostDialog } from "../components/Modal.tsx";
import { clampPopoverOffset, VIEWPORT_MARGIN } from "../components/Popover.tsx";
import { SimpleConfirmDialog } from "../components/SimpleConfirmDialog.tsx";
import { useToast } from "../components/Toast.tsx";
import { UploadProgressList } from "../components/UploadProgress.tsx";
import { startUpload, trackUpload } from "../components/useUploadProgress.ts";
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
  withLineEndingOf,
} from "./fileText.ts";
import {
  fileChangeErrorPresentation,
  fileExtractErrorPresentation,
  fileListErrorPresentation,
  fileOperationErrorPresentation,
  fileReadErrorPresentation,
  fileRollbackErrorPresentation,
  fileSaveErrorPresentation,
  fileTooLargePresentation,
  fileVersionReadErrorPresentation,
  isNameTaken,
} from "./serverFilesErrorPresentation.ts";
import {
  atRestWriteRefusal,
  finalSnapshotRefusal,
  normalizeState,
  serverAssignedKey,
} from "./serverState.ts";
import { isModLoader } from "./serverType.ts";
import {
  addStoredFile,
  getStoredFilesVersion,
  type StoredBatch,
  type StoredEntry,
  storedFilesChanged,
  storedFilesOf,
  subscribeStoredFiles,
} from "./storedFiles.ts";
import { watchBody } from "./unanswered.ts";
import { useFileBrowserParams } from "./urlState.ts";
import { useMountedRef } from "./useMountedRef.ts";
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
 * ZIP archive, so its saved name carries the `.zip` suffix.
 */
function downloadName(name: string, isDir: boolean): string {
  return isDir ? `${name}.zip` : name;
}

/**
 * Save the directory at `path` as `filename` by minting a self-authenticating
 * URL and handing it to the browser.
 *
 * The API builds a directory's zip incrementally, so the response declares no
 * `Content-Length`, and buffering it into a Blob to attach the Bearer header
 * would abort past {@link MAX_DOWNLOAD_BYTES}. A grant lives 30 s by default,
 * so minting and clicking are one step: never minted on render, on selection,
 * or cached.
 *
 * Single files stay on {@link downloadFile}: the API declares their
 * `Content-Length` when it knows the size, so an oversize one is rejected
 * before a byte is read and toasts the size. The anchor path has no such
 * pre-flight: it would save the error document under the intended filename.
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
 * Hands out the abort signal for a component's next file download. Starting a
 * new download aborts the one in flight, and unmounting the owning component
 * aborts whatever is still running. Callers swallow the resulting AbortError
 * via {@link isAbortError}: an intentional cancel is not a user-visible
 * failure.
 *
 * Fits views where a new request replaces the last (the Viewer's single file,
 * the Toolbar's bulk download). Where concurrent downloads of different files
 * are legitimate, use {@link useDownloadSignals}.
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
 * independent signal, and only unmounting the owning component aborts the ones
 * still in flight. Used by the Listing's row downloads, where starting a second
 * download must not cancel the first.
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
 * Recursively read all files from a dropped directory entry. `readEntries()`
 * may return only a batch of the entries (a browser limit), so it is called
 * until it returns none.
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
   * Cap on a multi-file bulk download's running byte total. Only tests pass it,
   * to trip the guard on a few small blobs.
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
  // refuses every write until the release (409 server_assigned), while it still
  // serves the reads: the writes are held, the downloads stay.
  const held = writeRefusal === "server_assigned";
  // Named by the Worker's refusal of the final snapshot, if any.
  const heldReason = serverAssignedKey(
    finalSnapshotRefusal(server.final_snapshot_refusal),
  );

  // `?dir=` and `?file=` follow the view, so the browser's Back and Forward
  // restore the prior one.
  const [urlParams, setUrlParams] = useFileBrowserParams();

  // The current directory's rel-path ("" is the working-set root) and the open
  // file, on a navigation history stack seeded from the URL, so a refresh or a
  // deep link restores the view.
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

  // In-app navigation sets the URL itself, in the same step as the view. The
  // browser's Back and Forward come in through the effect on `urlParams` below,
  // which compares the URL with the view.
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
    // Replace the URL rather than push: the navigation back to this view is no
    // new history entry.
    setUrlParams(target.dir, target.openFile, { replace: true });
  }, [canGoBack, navGoBack, setUrlParams]);
  const goForward = useCallback(() => {
    if (!canGoForward) return;
    const target = navGoForward();
    setUrlParams(target.dir, target.openFile, { replace: true });
  }, [canGoForward, navGoForward, setUrlParams]);

  // The browser's Back or Forward changed the URL. The effect runs only when
  // the URL changes: the router renders a pushed location after the view it was
  // pushed for, so the tab's own changes arrive already showing the view, and
  // pass. It uses `jumpTo` rather than `navNavigate`, which would push an entry
  // and drop the in-app forward ones.
  //
  // With unsaved edits it restores the URL and shows the discard confirmation
  // instead of navigating.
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

  // Where the focus goes once the viewer's own close or Delete has closed it:
  // to its file's row, the control that opened the file, or to the listing's
  // first row when the file has none. The viewer, and the confirm it opened,
  // leave with the focus, which drops to the page body, and from there the next
  // Tab leaves the page. A deleted file's row stays until the listing is read
  // again, and an emptied folder's message comes with that read, so the focus
  // waits for them. A focus the user has placed meanwhile stays.
  const focusAfterViewerRef = useRef<{
    row: HTMLElement | null;
    deleted: boolean;
  } | null>(null);
  const focusAfterViewer = (deleted: boolean) => {
    focusAfterViewerRef.current = {
      row: document.querySelector<HTMLElement>(
        ".file-list .file-row.active button.file-name",
      ),
      deleted,
    };
  };
  useLayoutEffect(() => {
    const target = focusAfterViewerRef.current;
    if (target === null || openFile !== null) return;
    if (document.activeElement !== document.body) {
      focusAfterViewerRef.current = null;
      return;
    }
    const row = target.row?.isConnected ? target.row : null;
    if (row !== null && target.deleted) return;
    // The first row's name, or an empty folder's message.
    const next =
      row ?? document.querySelector<HTMLElement>(".file-list button");
    if (next === null) return;
    focusAfterViewerRef.current = null;
    next.focus();
  });

  // Close the open file. Behind a draft, Discard closes it in the folder the
  // tab shows then, not the one it showed when asked: a step-up out of a folder
  // a change emptied moves the tab while the prompt is open.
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
    focusAfterViewerRef.current = null;
  }, []);

  // A navigation that unmounts the tab, to another tab of the server or another
  // page, asks before it drops a draft. The tab's own changes of the URL keep
  // the path and the hash, and ask above. A session that ended goes to /login
  // unasked: nothing could be saved.
  const blocker = useBlocker(
    ({ currentLocation, nextLocation }) =>
      hasDraft &&
      nextLocation.pathname !== "/login" &&
      (nextLocation.pathname !== currentLocation.pathname ||
        nextLocation.hash !== currentLocation.hash),
  );

  // A tab close, a refresh or a full-page navigation asks before it drops a
  // draft.
  useEffect(() => {
    if (!hasDraft) return;
    const handler = (e: BeforeUnloadEvent) => {
      e.preventDefault();
    };
    window.addEventListener("beforeunload", handler);
    return () => window.removeEventListener("beforeunload", handler);
  }, [hasDraft]);

  const [contentDirNotice, setContentDirNotice] = useState(false);

  // The selected file paths and the last-clicked index, for shift-click ranges.
  // The selection clears on a directory change.
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const lastClickedIdx = useRef<number | null>(null);

  const prevDirRef = useRef(dir);
  useEffect(() => {
    if (prevDirRef.current !== dir) {
      prevDirRef.current = dir;
      setSelected(new Set());
      lastClickedIdx.current = null;
    }
  }, [dir]);

  // Reset hasDraft when the open file changes or closes: a stale `true` would
  // block later navigation.
  const prevOpenFileRef = useRef(openFile);
  useEffect(() => {
    if (prevOpenFileRef.current !== openFile) {
      prevOpenFileRef.current = openFile;
      setHasDraft(false);
    }
  }, [openFile]);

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

  const storedVersion = useSyncExternalStore(
    subscribeStoredFiles,
    getStoredFilesVersion,
  );
  // biome-ignore lint/correctness/useExhaustiveDependencies: storedVersion stands for the entries
  const withStored = useCallback(
    (listing: DirListing): DirListing => {
      const entries = new Map(listing.entries.map((e) => [e.name, e]));
      let added = false;
      for (const [path, { kind, size }] of storedFilesOf(server.id)) {
        const name = path.split("/").at(-1) ?? path;
        if (joinPath(dir, name) !== path) continue;
        if (kind === "directory" && entries.has(name)) continue;
        entries.set(name, { name, kind, size });
        added = true;
      }
      if (!added) return listing;
      // In the API's order.
      return {
        ...listing,
        entries: [...entries.values()].sort((a, b) =>
          a.name < b.name ? -1 : 1,
        ),
      };
    },
    [server.id, dir, storedVersion],
  );

  const listKey = fileListKey(communityId, server.id, dir);
  const listing = useQuery({
    queryKey: listKey,
    enabled: canRead && !held,
    queryFn: async ({ signal }) => {
      const files = storedFilesOf(server.id);
      const settled = [...files].filter(([, e]) => e.batch.idle);
      const answer = (await api.get(
        `${filesBase(communityId, server.id)}?path=${encodeURIComponent(dir)}&list=true` as never,
        { signal },
      )) as DirListing;
      for (const [path, entry] of settled) {
        if (parentDir(path) === dir) entry.listed = true;
      }
      return answer;
    },
    select: withStored,
  });
  const listingState = classifyQueryResult(listing);

  // Drop the entries that the read on screen holds. Dropped as it answers, before
  // it is on screen, their rows would go and come back.
  // biome-ignore lint/correctness/useExhaustiveDependencies: a new read is the trigger
  useEffect(() => {
    const files = storedFilesOf(server.id);
    let dropped = false;
    for (const [path, entry] of files) {
      if (entry.listed && parentDir(path) === dir) {
        files.delete(path);
        dropped = true;
      }
    }
    if (dropped) storedFilesChanged();
  }, [listing.dataUpdatedAt, server.id, dir]);

  // On the object backend a folder made only by its files goes with the last of
  // them, and so does a parent that held only it (docs/app/STORAGE.md Section
  // 3.4). Its listing then answers 404, and the failed refetch keeps the old
  // listing on screen. Step up instead, with no new history entry. Each parent
  // that is gone too answers 404 in turn, until one lists or the tab is at the
  // root. A 404 still held from an earlier fetch waits for the current one.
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

  // The copy the API serves the reads from: the stored one at rest, the Worker's
  // live one while the server runs, and otherwise neither (409
  // server_unsettled), as `ReadFile` in servers/application/files.py decides.
  // The listing and the open file are read again when the copy changes, and
  // when one is served again.
  //
  // A stop holds its Worker until the final snapshot replaces the stored copy,
  // which until then is the one from before the run. So a held server counts as
  // serving neither, no file or folder is read, and the read waits for the
  // release.
  const running =
    server.desired_state === "running" &&
    server.observed_state === "running" &&
    server.assigned_worker_id !== null;
  const copy = running ? "live" : writeRefusal === null ? "stored" : null;
  // When the current or last run began, as far as this tab saw it.
  const liveSinceRef = useRef<number | null>(null);
  useLayoutEffect(() => {
    if (copy === "live") liveSinceRef.current = Date.now();
    if (copy === "stored") liveSinceRef.current = null;
  }, [copy]);

  // During a hold the tab shows only what it read during the run. The rest goes,
  // and so does a read in flight, which may answer with the stored copy.
  useLayoutEffect(() => {
    if (!held) return;
    const since = liveSinceRef.current ?? Number.POSITIVE_INFINITY;
    for (const read of ["list", "content"]) {
      const queryKey = ["files", read, communityId, server.id];
      for (const query of queryClient.getQueryCache().findAll({ queryKey })) {
        if (query.state.dataUpdatedAt < since) query.reset();
      }
      queryClient.cancelQueries({ queryKey });
    }
  }, [held, queryClient, communityId, server.id]);

  const copyRef = useRef(copy);
  useEffect(() => {
    if (copyRef.current === copy) return;
    copyRef.current = copy;
    if (copy === null) return;
    for (const read of ["list", "content"]) {
      queryClient.invalidateQueries({
        queryKey: ["files", read, communityId, server.id],
      });
    }
  }, [copy, queryClient, communityId, server.id]);

  // A delete, rename or rollback the store stopped answering during may have
  // landed in part or in full: say so, fetch the listing again, and run
  // `refresh`, which updates the rest of the tab as the change's success would,
  // so the tab shows what stands. Any other failure is the tab's usual toast.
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
  // hits.
  const [deletedHits, setDeletedHits] = useState<string[]>([]);

  // A delete, rename or move took `paths` away. What is one of them, or lies
  // inside one, leaves the search hits until the next search and the selection,
  // and the open file closes, through guardedClose, so an unsaved draft asks
  // first.
  //
  // A change finishes renders after it began, and the user may have opened
  // another file, typed a draft or entered another folder meanwhile, so this
  // reads the latest render's state through a ref.
  const onTakenRef = useRef((_paths: string[]) => {});
  onTakenRef.current = (paths: string[]) => {
    setDeletedHits((hits) => [...hits, ...paths]);
    const taken = (p: string) =>
      paths.some((path) => p === path || p.startsWith(`${path}/`));
    const files = storedFilesOf(server.id);
    for (const path of files.keys()) {
      if (taken(path)) files.delete(path);
    }
    storedFilesChanged();
    setSelected((current) => new Set([...current].filter((p) => !taken(p))));
    if (openFile !== null && taken(openFile)) {
      guardedClose();
    }
  };
  const onTaken = (paths: string[]) => onTakenRef.current(paths);

  const serverId = server.id;

  // Called after an upload, a drop's or a paste's file, or an extract. `written`
  // holds for the files it wrote. Their cached text is from before it, so it
  // goes: the viewer of one reads it again, and no old text is offered to a
  // Save.
  //
  // A draft of the open file stays while the file is read again: the viewer
  // judges it against what is read.
  const onWritten = useCallback(
    (written: (path: string) => boolean) => {
      const { openFile } = navRef.current;
      const drafted =
        hasDraftRef.current && openFile !== null && written(openFile)
          ? openFile
          : null;
      queryClient.resetQueries({
        queryKey: ["files", "content", communityId, serverId],
        predicate: ({ queryKey }) => {
          const path = String(queryKey[4]);
          return path !== drafted && written(path);
        },
      });
      if (drafted === null) return;
      queryClient.invalidateQueries({
        queryKey: fileContentKey(communityId, serverId, drafted),
      });
    },
    [queryClient, communityId, serverId],
  );

  /** Whether `folder` holds a `name` of that kind. `entries` is its listing as
   * the caller saw it, for when it is no longer cached. */
  const exists = useCallback(
    (
      folder: string,
      name: string,
      kind: StoredEntry["kind"],
      entries: DirEntry[],
    ) =>
      storedFilesOf(serverId).get(joinPath(folder, name))?.kind === kind ||
      (
        queryClient.getQueryData<DirListing>(
          fileListKey(communityId, serverId, folder),
        )?.entries ?? entries
      ).some(
        (e) =>
          e.name === name &&
          (e.kind === "directory") === (kind === "directory"),
      ),
    [queryClient, communityId, serverId],
  );

  const [uploadPreparing, setUploadPreparing] = useState(false);

  // The overwrite prompts not answered yet, the first one on screen. A paste, a
  // drop and an upload can run at once, and each waits for its own answer.
  const [overwritePrompts, setOverwritePrompts] = useState<OverwritePrompt[]>(
    [],
  );
  const overwritePromptId = useRef(0);
  const askOverwrite = useCallback(
    (fileName: string, showApplyAll = false) =>
      new Promise<OverwriteAnswer>((resolve) => {
        overwritePromptId.current += 1;
        const prompt: OverwritePrompt = {
          id: overwritePromptId.current,
          fileName,
          showApplyAll,
          answer: (result) => {
            setOverwritePrompts((prompts) =>
              prompts.filter((p) => p !== prompt),
            );
            resolve(result);
          },
        };
        setOverwritePrompts((prompts) => [...prompts, prompt]);
      }),
    [],
  );

  // `dir` is the folder the file was chosen in, held through the overwrite
  // prompt, so a Back or Forward while it is open does not move the upload.
  const upload = useMutation({
    mutationFn: ({ file, dir }: { file: File; dir: string }) => {
      const form = new FormData();
      form.append("file", file);
      return trackUpload(file, (onProgress, signal) =>
        postFormWithProgress(
          `${apiPath(
            "/api/communities/{community_id}/servers/{server_id}/files/upload",
            { community_id: communityId, server_id: serverId },
          )}?path=${encodeURIComponent(dir)}&extract=false` as never,
          form,
          onProgress,
          signal,
        ),
      );
    },
    onSuccess: (_data, { file, dir }) => {
      showToast(t("files.uploaded"), "success");
      refetchList();
      onWritten((path) => path === joinPath(dir, file.name));
    },
    onError: (error) => {
      if (isUploadAbortError(error)) return;
      onError(error);
    },
  });

  // A failed move of the item `name`: a destination that already holds the
  // name is worded with the item's name.
  const onMoveError = (error: unknown, name: string) => {
    if (isNameTaken(error)) {
      showToast(t("files.error.moveConflict", { name }), "error");
      return;
    }
    onChangeError(error);
  };

  const moveFiles = async (paths: string[], destDir: string) => {
    let movedAny = false;
    // Moved, or may have been: the open file closes if among them.
    const taken: string[] = [];
    for (const from of paths) {
      const name = from.split("/").at(-1) ?? from;
      const to = destDir === "" ? name : `${destDir}/${name}`;
      // Skip an item dropped on its current parent, which would move it onto
      // itself, and a folder dropped on itself, which the API refuses.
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
        onMoveError(error, name);
        if (fileChangeErrorPresentation(error) !== undefined) {
          taken.push(from);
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

  // Refs, so that a render's new onError and refetchList do not re-create the
  // onDrop handler.
  const onErrorRef = useRef(onError);
  onErrorRef.current = onError;
  const refetchListRef = useRef(refetchList);
  refetchListRef.current = refetchList;
  const listingDataRef = useRef(listing.data);
  listingDataRef.current = listing.data;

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
      // An internal move drag is handled by the folder and crumb targets.
      if (e.dataTransfer.types.includes("application/x-file-move")) return;

      // The browser clears the DataTransfer once the synchronous event handler
      // returns, so every access to it must come before the first await. A
      // FileSystemDirectoryEntry from webkitGetAsEntry() outlives the event.
      const droppedFiles: File[] = [];
      const droppedDirs: FileSystemDirectoryEntry[] = [];

      if (e.dataTransfer.items) {
        for (const item of e.dataTransfer.items) {
          if (item.kind !== "file") continue;
          // getAsFile() before webkitGetAsEntry(): in some browsers (Chrome) it
          // returns null after it.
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

      // The listing's entries as the drop saw them. The ref follows every
      // render, so a background refetch during an await below could change them
      // before the overwrite check runs.
      const listingEntries = listingDataRef.current?.entries;
      if (listingEntries === undefined) {
        showToast(t("files.error.folderNotListed"), "error");
        return;
      }

      // Show the preparing line before the potentially slow reading of folders.
      setUploadPreparing(true);
      await new Promise((resolve) => setTimeout(resolve, 0));

      let filesToUpload: Array<{ file: File; targetDir: string }> = [];

      try {
        for (const file of droppedFiles) {
          filesToUpload.push({ file, targetDir: dir });
        }

        for (const dirEntry of droppedDirs) {
          const dirFiles = await whileSessionLasts(
            readAllFiles(dirEntry, dirEntry.name),
          );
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
      } catch (error) {
        setUploadPreparing(false);
        onErrorRef.current(error);
        return;
      }

      // A dropped folder with the name of one in the current listing asks
      // before its files are merged into it.
      if (droppedDirs.length > 0) {
        const conflictingFolders = droppedDirs
          .map((d) => d.name)
          .filter((name) => exists(dir, name, "directory", listingEntries));

        if (conflictingFolders.length > 0) {
          setUploadPreparing(false);
          const folderName =
            conflictingFolders.length === 1
              ? conflictingFolders[0]
              : t("files.overwrite.multipleFolders", {
                  count: conflictingFolders.length,
                });
          const { action } = await askOverwrite(folderName);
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

      // Ask about each file that lands in the current directory over one of its
      // name. Files inside a dropped folder are not checked one by one: the
      // check above asks about the folder as a whole.
      const rootConflicts = filesToUpload.filter(
        ({ file, targetDir }) =>
          targetDir === dir && exists(dir, file.name, "file", listingEntries),
      );
      const hasMultipleConflicts = rootConflicts.length > 1;
      let overwriteAll = false;
      let skipAll = false;
      const skippedFiles = new Set<File>();

      for (const { file, targetDir } of filesToUpload) {
        if (
          targetDir === dir &&
          exists(dir, file.name, "file", listingEntries)
        ) {
          if (skipAll) {
            skippedFiles.add(file);
            continue;
          }
          if (!overwriteAll) {
            setUploadPreparing(false);
            const { action, applyAll } = await askOverwrite(
              file.name,
              hasMultipleConflicts,
            );
            // Yield so React commits the dialog's dismissal.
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

      const stored: StoredBatch = { idle: false };
      // The folder on screen is listed already. The ones above `path` are created
      // with it.
      const addStoredFolder = (path: string) => {
        for (let p = path; p !== dir; p = parentDir(p)) {
          addStoredFile(serverId, p, {
            kind: "directory",
            size: 0,
            batch: stored,
          });
        }
      };
      // The folders are created only now, so an answer that sends nothing leaves
      // the server as it was.
      const hasDirectories = droppedDirs.length > 0;
      if (hasDirectories) {
        setUploadPreparing(true);
        const uniqueDirs = [...new Set(approvedFiles.map((f) => f.targetDir))];
        uniqueDirs.sort((a, b) => a.split("/").length - b.split("/").length);
        for (const dirPath of uniqueDirs) {
          try {
            await api.post(
              `${apiPath(
                "/api/communities/{community_id}/servers/{server_id}/files/directories",
                { community_id: communityId, server_id: serverId },
              )}?path=${encodeURIComponent(dirPath)}` as never,
            );
            addStoredFolder(dirPath);
          } catch {
            // An existing folder is no error here. A failure that matters
            // fails the uploads into the folder too, and they report it.
          }
        }
      }

      // The bar offers Cancel until loaded reaches total, and Cancel here also
      // stops the files not yet sent, so the batch must reach its total only
      // once the last request's body is sent. A sent request counts its own
      // total, form encoding included; a file not yet sent counts its size plus
      // one byte for the encoding its request has not reported yet.
      let unsentBytes = approvedFiles.reduce(
        (sum, { file }) => sum + file.size + 1,
        0,
      );
      setUploadPreparing(false);
      const batch = startUpload(
        approvedFiles.length === 1
          ? approvedFiles[0].file.name
          : t("files.upload.batch", { count: approvedFiles.length }),
        unsentBytes,
      );
      const { signal } = batch;
      // Yield so React commits the progress bar before the uploads start.
      await new Promise((resolve) => setTimeout(resolve, 0));

      // One request at a time. A failed one stops the files after it. Cancel
      // stops the request still sending its body and the files not yet sent,
      // but the API carries out a request whose body is sent, so the drop waits
      // for its answer. However the drop ends, the list is fetched if any file
      // was stored or a folder may have been created.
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
              batch.onProgress(
                fileBaseLoaded + loaded,
                fileBaseLoaded + requestBytes + laterBytes,
              );
            },
            request.signal,
          );
          cumulativeLoaded += requestBytes;
          uploaded++;
          addStoredFolder(targetDir);
          const path = joinPath(targetDir, file.name);
          addStoredFile(serverId, path, {
            kind: "file",
            size: file.size,
            batch: stored,
          });
          onWritten((written) => written === path);
        } catch (error) {
          if (!isUploadAbortError(error)) onErrorRef.current(error);
          break;
        } finally {
          signal.removeEventListener("abort", cancelRequest);
        }
      }

      batch.end();
      if (uploaded === total) {
        showToast(
          total === 1
            ? t("files.uploaded")
            : t("files.bulk.upload.done", { done: uploaded }),
          "success",
        );
      }
      stored.idle = true;
      if (uploaded > 0 || hasDirectories) refetchListRef.current();
    },
    [
      dropEnabled,
      dir,
      communityId,
      serverId,
      showToast,
      onWritten,
      askOverwrite,
      exists,
    ],
  );

  // A drop anywhere on the document, or a drag that ends, also resets the
  // overlay, which the zone's count of dragenter and dragleave events could
  // otherwise leave stuck.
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

  // The paths of the copied files. They outlive a directory change.
  const [clipboard, setClipboard] = useState<string[]>([]);

  // Each dialog holds the paths it acts on, or the folder it creates in, from
  // the click or key press that opened it, so a Back or Forward while it is open
  // does not change its target. The state lives here and not in the listing,
  // which unmounts while a folder loads.
  //
  // The user can close a rename, delete or New folder dialog while its request
  // runs and open another. Each opening has its own object, even on the same
  // path, so a request's outcome closes the dialog that sent it and no other
  // (closed).
  //
  // The Delete key's paths.
  const [kbDeleting, setKbDeleting] = useState<string[] | null>(null);
  // The menu's rename and F2's.
  const [renaming, setRenaming] = useState<{ path: string } | null>(null);
  const [mkdirIn, setMkdirIn] = useState<{ dir: string } | null>(null);
  const [moving, setMoving] = useState<string | null>(null);
  // The toolbar's bulk delete and move: the selection each acts on.
  const [bulkDeleting, setBulkDeleting] = useState<string[] | null>(null);
  const [bulkMoving, setBulkMoving] = useState<string[] | null>(null);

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
    onSuccess: (_data, paths) => {
      showToast(t("files.deleted"), "success");
      setKbDeleting(closed(paths));
      setSelected(new Set());
      refetchList();
    },
    onError: (_error, paths) => {
      setKbDeleting(closed(paths));
      refetchList();
    },
  });

  // The menu's delete, and the viewer's of the open file (`viewer`). A file the
  // listing leaves out, a `.dir` file found by a search say, has no row to
  // delete it from.
  const [deleting, setDeleting] = useState<{
    path: string;
    viewer?: boolean;
  } | null>(null);
  const remove = useMutation({
    mutationFn: ({ path }: { path: string; viewer?: boolean }) =>
      api.delete(
        `${filesBase(communityId, serverId)}?path=${encodeURIComponent(path)}` as never,
      ),
    onSuccess: (_data, dialog) => {
      showToast(t("files.deleted"), "success");
      setDeleting(closed(dialog));
      refetchList();
      if (dialog.viewer) focusAfterViewer(true);
      onTaken([dialog.path]);
    },
    onError: (error, dialog) => {
      setDeleting(closed(dialog));
      onChangeError(error, () => onTaken([dialog.path]));
    },
  });

  /** Paste copied files into the current directory (download + upload). */
  const pasteFilesRef = useRef(async () => {});
  pasteFilesRef.current = async () => {
    if (clipboard.length === 0) return;
    // What a paste would replace is not known before the folder is listed.
    if (listing.data === undefined) {
      showToast(t("files.error.folderNotListed"), "error");
      return;
    }
    const { entries } = listing.data;
    const stored: StoredBatch = { idle: false };
    const total = clipboard.length;
    let pasted = 0;
    for (const srcPath of clipboard) {
      const name = srcPath.split("/").at(-1) ?? srcPath;
      if (exists(dir, name, "file", entries)) {
        // No answer comes once the tab is left.
        stored.idle = true;
        const { action } = await askOverwrite(name);
        stored.idle = false;
        if (action === "cancel") break; // what is pasted already stays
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
        await trackUpload(file, (onProgress, signal) =>
          postFormWithProgress(
            `${apiPath(
              "/api/communities/{community_id}/servers/{server_id}/files/upload",
              { community_id: communityId, server_id: serverId },
            )}?path=${encodeURIComponent(dir)}&extract=false` as never,
            form,
            onProgress,
            signal,
          ),
        );
        pasted++;
        const path = joinPath(dir, name);
        addStoredFile(serverId, path, {
          kind: "file",
          size: file.size,
          batch: stored,
        });
        onWritten((written) => written === path);
      } catch (error) {
        if (isUploadAbortError(error)) break; // what is pasted already stays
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
    stored.idle = true;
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

  useEffect(() => {
    const handler = (e: KeyboardEvent) => {
      // While a modal is open, its keys are the dialog's, not the listing's
      // behind it. A key the IME is composing with is the IME's.
      if (topmostDialog() !== null || isComposing(e)) {
        return;
      }
      // Skip when a text field is focused: the user is typing, not issuing a
      // file command. A checkbox or another control lets the keys through: a
      // click on a row's checkbox focuses it, and the keys act on the selection
      // it just made.
      const target = e.target as HTMLElement;
      if (
        (target instanceof HTMLInputElement &&
          !NON_TEXT_INPUT_TYPES.has(target.type)) ||
        target.tagName === "TEXTAREA" ||
        target.isContentEditable
      ) {
        return;
      }
      // Nor while the context menu or a menu button's menu, as Stop's, is
      // open: its keys are the menu's. Only these two count, so no other menu
      // in the page can switch the shortcuts off.
      if (document.querySelector(".file-context-menu, .menu-panel") !== null) {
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
            setRenaming({ path: selectedPath });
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
        // An Escape a menu already handled keeps the selection.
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
        // shown as plain text and skipped.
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

  // The first overwrite prompt waits while any other dialog of the tab is open, so
  // a click meant for that one never lands on Overwrite. Once on screen it stays,
  // beside the confirm for leaving that a Back opens.
  const tabDialogOpen =
    discardConfirmOpen ||
    blocker.state === "blocked" ||
    deleting !== null ||
    kbDeleting !== null ||
    renaming !== null ||
    mkdirIn !== null ||
    moving !== null ||
    bulkDeleting !== null ||
    bulkMoving !== null;
  const [viewerDialogOpen, setViewerDialogOpen] = useState(false);
  const firstPrompt = overwritePrompts[0] ?? null;
  const [shownPrompt, setShownPrompt] = useState<OverwritePrompt | null>(null);
  const overwritePrompt =
    firstPrompt === shownPrompt || !(tabDialogOpen || viewerDialogOpen)
      ? firstPrompt
      : null;
  if (overwritePrompt !== shownPrompt) {
    setShownPrompt(overwritePrompt);
  }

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
        running={notAtRest}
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
        onMoveError={onMoveError}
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
        bulkDeleting={bulkDeleting}
        setBulkDeleting={setBulkDeleting}
        bulkMoving={bulkMoving}
        setBulkMoving={setBulkMoving}
      />
      <div className="file-nav">
        <ActionButton
          type="button"
          className="btn sm ghost"
          disabled={!canGoBack}
          onClick={guardedGoBack}
          aria-label={t("files.nav.back")}
        >
          &larr;
        </ActionButton>
        <ActionButton
          type="button"
          className="btn sm ghost"
          disabled={!canGoForward}
          onClick={guardedGoForward}
          aria-label={t("files.nav.forward")}
        >
          &rarr;
        </ActionButton>
        <Crumbs
          dir={dir}
          serverName={server.name}
          onNavigate={navigateDir}
          dropEnabled={dropEnabled}
          onMoveTo={moveFiles}
        />
      </div>
      {uploadPreparing && (
        <div className="upload-preparing">{t("files.upload.preparing")}</div>
      )}
      <UploadProgressList />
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
            <p className="sub">
              {t(held ? "files.heldRead" : "files.loading")}
            </p>
          ) : /* Error only when there is nothing to show: a failed background
               refetch keeps `data`, so the cached listing keeps rendering. */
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
              onRename={(path) => setRenaming({ path })}
              onDelete={(path) => setDeleting({ path })}
              onMove={setMoving}
              onNewFolder={() => setMkdirIn({ dir })}
              onError={onError}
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
                const entries = listing.data?.entries ?? [];
                if (!exists(dir, fileName, "file", entries)) return true;
                const { action } = await askOverwrite(fileName);
                return action === "overwrite";
              }}
              onExtract={(file) => {
                const form = new FormData();
                form.append("file", file);
                // The archive's members are not known here: any file in the
                // folder or below it may be one.
                const readAgain = () => {
                  refetchList();
                  onWritten((path) => dir === "" || path.startsWith(`${dir}/`));
                };
                const body = watchBody(file.size);
                trackUpload(file, (onProgress, signal) =>
                  postFormWithProgress(
                    `${apiPath(
                      "/api/communities/{community_id}/servers/{server_id}/files/upload",
                      { community_id: communityId, server_id: serverId },
                    )}?path=${encodeURIComponent(dir)}&extract=true` as never,
                    form,
                    body.watch(onProgress),
                    signal,
                  ),
                ).then(
                  () => {
                    showToast(t("files.uploaded"), "success");
                    readAgain();
                  },
                  (error) => {
                    if (isUploadAbortError(error)) return;
                    const unanswered = fileExtractErrorPresentation(
                      error,
                      body.sent,
                    );
                    if (unanswered === undefined) onError(error);
                    else showToast(t(unanswered.key), "error");
                    // The members before the failure are written.
                    readAgain();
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
              onClose={() => {
                focusAfterViewer(false);
                guardedClose();
              }}
              onDelete={() => setDeleting({ path: openFile, viewer: true })}
              onError={onError}
              onChangeError={onChangeError}
              onDraftChange={setHasDraft}
              onDialogOpenChange={setViewerDialogOpen}
              promptWaiting={overwritePrompts.length > 0}
              copy={copy}
              otherDialogOpen={tabDialogOpen || overwritePrompt !== null}
            />
          </div>
        )}
      </div>
      <SimpleConfirmDialog
        open={deleting !== null}
        title={t("files.delete.dialogTitle")}
        body={t("files.delete.dialogBody")}
        confirmLabel={t("files.delete.confirm")}
        busy={remove.isPending && remove.variables === deleting}
        onConfirm={() => deleting !== null && remove.mutate(deleting)}
        onClose={() => setDeleting(null)}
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
        busy={kbDelete.isPending && kbDelete.variables === kbDeleting}
        onConfirm={() => kbDeleting !== null && kbDelete.mutate(kbDeleting)}
        onClose={() => setKbDeleting(null)}
      />
      {renaming !== null && (
        <RenameDialog
          path={renaming.path}
          communityId={communityId}
          serverId={serverId}
          onClose={() => setRenaming(closed(renaming))}
          onRenamed={(taken) => {
            setRenaming(closed(renaming));
            refetchList();
            onTaken(taken);
          }}
          onError={(error, taken) => onChangeError(error, () => onTaken(taken))}
        />
      )}
      {mkdirIn !== null && (
        <MkdirDialog
          dir={mkdirIn.dir}
          communityId={communityId}
          serverId={serverId}
          onClose={() => setMkdirIn(closed(mkdirIn))}
          onCreated={() => {
            setMkdirIn(closed(mkdirIn));
            refetchList();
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
            void moveFiles([moving], dest);
          }}
        />
      )}
      <SimpleConfirmDialog
        open={discardConfirmOpen || blocker.state === "blocked"}
        title={t("files.unsaved.title")}
        body={t("files.unsaved.body")}
        confirmLabel={t("files.unsaved.discard")}
        onConfirm={() => {
          if (blocker.state === "blocked") {
            blocker.proceed();
          } else {
            confirmDiscard();
          }
        }}
        onClose={() => {
          blocker.reset?.();
          cancelDiscard();
        }}
      />
      {overwritePrompt !== null && (
        <OverwriteConfirmDialog
          key={overwritePrompt.id}
          fileName={overwritePrompt.fileName}
          showApplyAll={overwritePrompt.showApplyAll}
          onOverwrite={(applyAll) =>
            overwritePrompt.answer({ action: "overwrite", applyAll })
          }
          onSkip={(applyAll) =>
            overwritePrompt.answer({ action: "skip", applyAll })
          }
          onCancel={() =>
            overwritePrompt.answer({ action: "cancel", applyAll: false })
          }
        />
      )}
    </section>
  );
}

interface OverwriteAnswer {
  action: "overwrite" | "skip" | "cancel";
  applyAll: boolean;
}

interface OverwritePrompt {
  id: number;
  fileName: string;
  showApplyAll: boolean;
  answer: (result: OverwriteAnswer) => void;
}

/** The state once `dialog` closes: a dialog opened since stays open. */
function closed<T>(dialog: T) {
  return (open: T | null) => (open === dialog ? null : open);
}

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
      <span>{message}</span> <Link to="#plugins">{linkLabel}</Link>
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

function SearchBox({
  communityId,
  serverId,
  running,
  deleted,
  onSearch,
  onOpen,
  onError,
}: {
  communityId: string;
  serverId: string;
  /** Not at rest: the API searches only the stored copy of a server at rest. */
  running: boolean;
  /**
   * Paths a delete, rename or move took since the last search: the hits they
   * are, or hold, are left out.
   */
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
        <ActionButton
          type="submit"
          className="btn sm"
          disabled={running || query.trim().length === 0 || search.isPending}
          title={running ? t("files.error.notStopped") : undefined}
        >
          {t("files.search.submit")}
        </ActionButton>
      </form>
      {/* A refusal for the server's state is toasted with the stop reason, which
          a retry does not get past. */}
      {search.isError &&
        !(
          search.error instanceof ApiError &&
          search.error.reason === "server_unsettled"
        ) && <p className="field-error">{t("files.search.error")}</p>}
      {results !== undefined &&
        (hits.length === 0 ? (
          <p className="sub">
            {t(
              results.truncated
                ? "files.search.emptyTruncated"
                : "files.search.empty",
            )}
          </p>
        ) : (
          <>
            {results.truncated && (
              <p className="field-hint">
                {t(
                  // A narrower query stops at the file or the time limit too.
                  results.stopped_by === "results"
                    ? "files.search.truncated"
                    : "files.search.partial",
                )}
              </p>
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
  onRename,
  onDelete,
  onMove,
  onNewFolder,
  onError,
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
  /** The menu's items that open a dialog. `path` is the entry's, from the
   * working-set root. */
  onRename: (path: string) => void;
  onDelete: (path: string) => void;
  onMove: (path: string) => void;
  onNewFolder: () => void;
  onError: (error: unknown) => void;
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
  const uploadRef = useRef<HTMLInputElement>(null);
  const [contextMenu, setContextMenu] = useState<{
    entry: DirEntry | null;
    x: number;
    y: number;
  } | null>(null);
  // A change of folder, by a Back or Forward say, closes the menu: its items
  // act on the folder shown, and the row it was opened on is not in the next
  // one. One that keeps the folder leaves it open.
  const [menuDir, setMenuDir] = useState(dir);
  if (menuDir !== dir) {
    setMenuDir(dir);
    setContextMenu(null);
  }

  const nextDownloadSignal = useDownloadSignals();
  const download = useMutation({
    mutationFn: (entry: DirEntry) => {
      const path = joinPath(dir, entry.name);
      const filename = downloadName(entry.name, entry.kind === "directory");
      // A directory's zip has no declared size to cap up front, so the browser
      // saves it from a minted URL instead of the tab buffering it.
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

  const [folderDropTarget, setFolderDropTarget] = useState<string | null>(null);

  const handleDragStart = (e: React.DragEvent, full: string) => {
    if (!dropEnabled) {
      e.preventDefault();
      return;
    }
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
    // Files from the computer go on to the drop zone around the rows.
    if (!e.dataTransfer.types.includes("application/x-file-move")) return;
    e.preventDefault();
    e.stopPropagation();
    setFolderDropTarget(null);
    if (!dropEnabled) return;
    const raw = e.dataTransfer.getData("application/x-file-move");
    const paths = JSON.parse(raw) as string[];
    const destDir = joinPath(dir, entry.name);
    void onMoveTo(paths, destDir);
  };

  return (
    <>
      {listing.truncated && (
        <div className="notice warn">{t("files.truncated")}</div>
      )}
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
          // Empty space only: a file row opens its own menu.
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
                // button that opens the empty-space menu.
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
                // server: the Worker refuses to read it, so it is not offered
                // to open.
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
                      onRename(joinPath(dir, ctxEntry.name));
                    }
                  : undefined
              }
              onDelete={
                ctxEntry
                  ? () => {
                      setContextMenu(null);
                      onDelete(joinPath(dir, ctxEntry.name));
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
                      onMove(joinPath(dir, ctxEntry.name));
                    }
                  : undefined
              }
              onUpload={() => {
                setContextMenu(null);
                uploadRef.current?.click();
              }}
              onNewFolder={() => {
                setContextMenu(null);
                onNewFolder();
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

/**
 * Whether FileContextMenu would show any item for `entry` (`null` is empty
 * space); keep in step with its item conditions. A readable entry always has
 * Open. A special row or empty space has only the edits, so with none to offer
 * (a server not at rest or held, or no file:edit) the menu would be an empty
 * frame, and it is not opened at all.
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
  // taller than the window, where it scrolls. The bounds are the window less
  // its scrollbars, which a fixed element must not slide under. A toast shows
  // over the menu (docs/ui/WEBUI_SPEC.md Section 7.4), so a menu in line with
  // the toast stack ends above it. An empty stack has no height.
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
      // Escape under an open modal closes the modal, not this menu. One that
      // cancels an IME conversion is the IME's.
      if (e.key === "Escape" && topmostDialog() === null && !isComposing(e)) {
        e.stopImmediatePropagation();
        onClose();
      }
    };
    document.addEventListener("mousedown", handleClick);
    // The capture phase, so this runs before the tab's own keydown listener,
    // whose Escape would clear the selection.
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
  onDialogOpenChange,
  promptWaiting,
  copy,
  otherDialogOpen,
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
  /** A failed rollback: it may have landed. */
  onChangeError: (error: unknown, refresh?: () => void) => void;
  onDraftChange: (hasDraft: boolean) => void;
  /** Told whether the question about the draft or the Version history is on
   * screen. */
  onDialogOpenChange: (open: boolean) => void;
  /** An overwrite prompt is on screen, or waits for a dialog to close. */
  promptWaiting: boolean;
  /** The copy the API serves the reads from. With none a read is refused. The
   * tab reads again when the copy changes. */
  copy: "live" | "stored" | null;
  /** Whether another dialog of the tab is open: a question waits for it. */
  otherDialogOpen: boolean;
}) {
  const { showToast } = useToast();
  const onForbidden = useOnForbidden();
  const queryClient = useQueryClient();
  const nextDownloadSignal = useDownloadSignal();
  // `null` until the user edits, so an untouched view always reflects the
  // server's content even after a save invalidates and refetches it.
  const [draft, setDraft] = useState<Draft | null>(null);
  useEffect(() => {
    onDraftChange(draft !== null);
  }, [draft, onDraftChange]);
  const [historyOpen, setHistoryOpen] = useState(false);
  const heldId = useId();

  const canHistory = can("file:history", { serverId });

  const contentKey = fileContentKey(communityId, serverId, path);
  const content = useQuery({
    queryKey: contentKey,
    enabled: !held,
    queryFn: ({ signal }) =>
      api.get(
        `${filesBase(communityId, serverId)}?path=${encodeURIComponent(path)}` as never,
        { signal },
      ) as Promise<FileContent>,
  });
  // While a rollback of the file is in flight, the text in view is the one it
  // replaces, so no viewer of the file takes typing or a Save. This includes
  // one reopened since the rollback started: its draft is out of the rollback's
  // reach, so it gets none.
  const rollingBack =
    useIsMutating({
      mutationKey: rollbackKey(communityId, serverId, path),
    }) > 0;

  const save = useMutation({
    mutationKey: saveKey(communityId, serverId, path),
    // Written back in the charset and with the line ending the file was read in.
    mutationFn: async ({ text, read }: { text: string; read: DecodedText }) => {
      const content_base64 = encodeTextBase64(
        withLineEndingOf(read.text, text),
        read.charset,
      );
      await api.put(
        `${filesBase(communityId, serverId)}?path=${encodeURIComponent(path)}` as never,
        { body: JSON.stringify({ content_base64 }) },
      );
      return content_base64;
    },
    onSuccess: (content_base64, { text }) => {
      showToast(t("files.saved"), "success");
      // The saved bytes replace the cached ones before the draft goes, so the
      // editor never falls back to the old text during the refetch.
      queryClient.setQueryData<FileContent>(
        contentKey,
        (old) => old && { ...old, content_base64 },
      );
      queryClient.invalidateQueries({ queryKey: contentKey });
      // Text typed since the click on Save is a new draft, on what was saved:
      // keep it.
      setDraft((current) =>
        current === null || current.text === text
          ? null
          : { ...current, base: content_base64 },
      );
    },
    // A save has one message of its own; every other failure is the tab's to
    // present.
    onError: (error) => {
      const presentation = fileSaveErrorPresentation(error);
      if (presentation === undefined) {
        onError(error);
        return;
      }
      showToast(t(presentation.key), "error");
    },
  });

  // The query keeps a failure until the next read settles. One from before the
  // copy changed says nothing about the copy now served.
  const [earlier, setEarlier] = useState({ copy, failedAt: 0 });
  if (earlier.copy !== copy) {
    setEarlier({ copy, failedAt: content.errorUpdatedAt });
  }
  // The API may serve no copy before the tab hears of it. The change is still to
  // come then, and the read after it with it.
  const refused =
    copy === null ||
    content.errorUpdatedAt === earlier.failedAt ||
    (content.error instanceof ApiError &&
      content.error.reason === "server_unsettled");
  // A Cancel after a failed read holds until a read succeeds.
  if (draft?.unreadKept && content.isSuccess) {
    setDraft({ ...draft, unreadKept: false });
  }

  // What to ask about the draft: the file is read with other content than the
  // draft was written on, or could not be read again, so that it is not known.
  // This follows the reads, whatever caused them, and Save waits for a read that
  // is out and for the answer. A read during a save may already hold what it
  // saves.
  let question: "changed" | "unread" | null = null;
  if (draft !== null && !save.isPending) {
    if (content.isError) {
      if (!refused && !draft.unreadKept) {
        question = "unread";
      }
    } else if (
      content.data !== undefined &&
      content.data.content_base64 !== draft.base
    ) {
      question = "changed";
    }
  }
  // A read may make the question on screen moot. It closes then, but not while an
  // overwrite prompt waits to take its place under a click.
  const [shownQuestion, setShownQuestion] = useState<typeof question>(null);
  if (question === null && promptWaiting && draft !== null) {
    question = shownQuestion;
  }
  const questionOpen = question !== null && !historyOpen && !otherDialogOpen;
  if (shownQuestion !== (questionOpen ? question : null)) {
    setShownQuestion(questionOpen ? question : null);
  }
  useEffect(() => {
    if (!questionOpen) return;
    onDialogOpenChange(true);
    return () => onDialogOpenChange(false);
  }, [questionOpen, onDialogOpenChange]);
  const discardDraft = () => {
    setDraft(null);
    if (question === "unread") {
      queryClient.resetQueries({ queryKey: contentKey });
    }
  };
  // The draft stays, over the content read. After a failed read there is none:
  // the next one that succeeds is judged against the same base.
  const keepDraft = () => {
    setShownQuestion(null);
    setDraft(
      (current) =>
        current && {
          ...current,
          ...(question === "unread"
            ? { unreadKept: true }
            : { base: content.data?.content_base64 ?? null }),
        },
    );
  };

  const contentState = classifyQueryResult(content);
  // A refetch that answers 404 says the file is gone, whoever deleted it: the
  // cached content is not shown, nor offered to a Save that would recreate it.
  // A draft keeps the editor, so typed text stays in view.
  const contentGone =
    draft === null &&
    content.error instanceof ApiError &&
    content.error.status === 404;
  // A read refused for its size, the first or a refetch, says the file is over
  // the 4 MiB the API reads. The head stays, for its Download, History and
  // Delete, and the cached content, from before a rollback to a version over 4
  // MiB say, is neither shown nor offered to a Save. A draft keeps the editor,
  // as for a file gone.
  //
  // A refetch of a read that left no data forgets its error, so the last
  // settled read's verdict is kept: the head and an open History drawer stay
  // through a rollback or a focus refetch.
  const refusedForSize =
    content.error instanceof ApiError && content.error.status === 413;
  const [settledTooLarge, setSettledTooLarge] = useState(refusedForSize);
  if (contentState.kind !== "pending" && refusedForSize !== settledTooLarge) {
    setSettledTooLarge(refusedForSize);
  }
  const contentTooLarge =
    draft === null &&
    (contentState.kind === "pending" ? settledTooLarge : refusedForSize);

  // A 403 read means the cached capabilities are stale.
  useEffect(() => {
    if (content.isError) {
      onForbidden(content.error);
    }
  }, [content.isError, content.error, onForbidden]);

  // Whether a read has put the file's content in view. A rollback drops the
  // cached content, so the read after it is pending again: the head, and an
  // open History drawer, stay through it. While the server is held no read
  // comes, so the head shows without one, and stays through the read at the
  // release.
  const [shown, setShown] = useState(false);
  if ((contentState.kind === "data" || held) && !shown) {
    setShown(true);
  }

  if (contentState.kind === "pending" && !contentTooLarge && !shown) {
    return <p className="sub">{t("files.loading")}</p>;
  }
  // Error when there is nothing to show or the file is gone. Any other failed
  // background refetch keeps `data`, so the cached content keeps rendering, and
  // a draft keeps the editor.
  //
  // The head keeps the path and the close, so a pane opened on a file that is
  // not there, from a stale search hit say, still says which file and closes.
  if (
    !contentTooLarge &&
    ((contentState.kind === "error" && draft === null) || contentGone)
  ) {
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
  // With a draft, the editor stays when the content is not text or could not be
  // read. It is hidden while the server is held, as the text under it is.
  const decoded =
    current !== null && isProbablyText(current)
      ? decodeBase64Text(current, { path, mcVersion })
      : draft !== null && (current !== null || !held)
        ? draft.read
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
            <ActionButton
              type="button"
              className="btn sm primary"
              disabled={
                draft === null ||
                save.isPending ||
                held ||
                rollingBack ||
                content.fetchStatus !== "idle" ||
                question !== null
              }
              aria-describedby={held ? heldId : undefined}
              onClick={() =>
                draft !== null &&
                save.mutate({ text: draft.text, read: decoded })
              }
            >
              {t("files.save")}
            </ActionButton>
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
          onOpenChange={onDialogOpenChange}
          onClose={() => setHistoryOpen(false)}
          onRolledBack={(versionId) => {
            // A version's text the drawer read, for a preview or a diff, is
            // known: it replaces the cached one before the draft goes, as a
            // save's does. Any other version drops the cached text, which is
            // from before the rollback: the viewer, this one or one reopened,
            // waits for the read and shows its text or its error. A viewer
            // reopened while the rollback was in flight took no typing, so it
            // holds no draft. No text from before the rollback is offered to a
            // Save.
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
      <FirstClickOnly>
        <SimpleConfirmDialog
          open={questionOpen}
          title={t(
            question === "unread"
              ? "files.unreadUnderDraft.title"
              : "files.changed.title",
          )}
          body={t(
            question === "unread"
              ? "files.unreadUnderDraft.body"
              : "files.changed.body",
          )}
          confirmLabel={t("files.unsaved.discard")}
          onConfirm={discardDraft}
          onClose={keepDraft}
        />
      </FirstClickOnly>
      {current === null && !isText ? (
        contentTooLarge ? (
          <p className="field-error">
            {t(fileTooLargePresentation(running).key)}
          </p>
        ) : (
          <p className="sub">{t(held ? "files.heldRead" : "files.loading")}</p>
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
            value={draft?.text ?? decoded.text}
            onChange={
              rollingBack
                ? undefined
                : (e) => {
                    // A failed read from before the draft is not asked about.
                    const { base, unreadKept } = draft ?? {
                      base: current,
                      unreadKept: content.isError,
                    };
                    setDraft({
                      text: e.target.value,
                      read: decoded,
                      base,
                      unreadKept,
                    });
                  }
            }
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

/** Unsaved text in the editor. */
interface Draft {
  text: string;
  /** The content the text was last typed over. It keeps the draft in the editor,
   * and tells a Save its charset and line ending, when a refetch answers with
   * content that is not text, or fails. */
  read: DecodedText;
  /** The content (base64) the draft was written on, or that the user kept it
   * over since. */
  base: string | null;
  /** The user kept the draft over a failed read. Further failures ask nothing
   * until a read succeeds. */
  unreadKept: boolean;
}

/** The key of a folder's listing. */
function fileListKey(communityId: string, serverId: string, dir: string) {
  return ["files", "list", communityId, serverId, dir];
}

/** The key of a file's current content. */
function fileContentKey(communityId: string, serverId: string, path: string) {
  return ["files", "content", communityId, serverId, path];
}

function versionContentKey(
  communityId: string,
  serverId: string,
  path: string,
  versionId: string | null,
) {
  return ["files", "version", communityId, serverId, path, versionId];
}

/** The key of a file's rollback, which its viewers wait on. */
function rollbackKey(communityId: string, serverId: string, path: string) {
  return ["files", "rollback", communityId, serverId, path];
}

/** The key of a file's save, which its rollback waits on. */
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
   * when it is too large to read.
   */
  current: string | null;
}

/** The most diff lines the view renders; the rest are counted. */
const MAX_DIFF_LINES = 1000;

/**
 * A change's line diff as text: a unified diff, each line prefixed `+`, `-` or
 * a space, so colour is not the only signal.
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
 * What one change did to the file, from its version to the next newer one or
 * the current file. The sizes are checked before any read: a side over the edit
 * cap is neither read nor compared.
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
  // A read the API refused for its size is too large as well.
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
 * Who changed the file away from a version, and how: the username, or the
 * shortened id of a user who no longer exists, and the operation's audit label.
 * A version with no recorded origin says so.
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
        <span
          className="files-history-author"
          title={version.changed_by ?? undefined}
        >
          {author}
        </span>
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
  onOpenChange,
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
   * `null` when it is too large to read, or `undefined` while it is read again
   * after a rollback.
   */
  currentContent: string | null | undefined;
  canRollback: boolean;
  /** Not at rest: a rollback republishes the at-rest copy, so none. */
  running: boolean;
  /** At rest, but the stop's Worker still holds the server: no rollback. */
  held: boolean;
  /** Why it is held, shown beside the held confirm. */
  heldReason: TranslationKey;
  /** Told that the drawer is on screen, and when it goes. */
  onOpenChange: (open: boolean) => void;
  onClose: () => void;
  onRolledBack: (versionId: string) => void;
  onChangeError: (error: unknown, refresh?: () => void) => void;
}) {
  const { showToast } = useToast();
  const queryClient = useQueryClient();
  useEffect(() => {
    onOpenChange(true);
    return () => onOpenChange(false);
  }, [onOpenChange]);
  const [confirming, setConfirming] = useState<string | null>(null);
  // The version selected for a read-only content preview, or `null` when the
  // preview is closed.
  const [previewing, setPreviewing] = useState<string | null>(null);
  // The change whose diff is open, or `null` when none is.
  const [comparing, setComparing] = useState<FileChange | null>(null);
  // Why the confirm is held, if it is: the rollback's own words while the
  // server is not at rest, the release reason while it is held.
  const refusalReason: TranslationKey | null = running
    ? "files.error.rollbackServerMustBeStopped"
    : held
      ? heldReason
      : null;
  const refusalId = useId();
  // A rollback of the file in flight, from this drawer or one closed since,
  // holds the confirm, and so does a save in flight: one that answered after
  // the rollback would put the text from before it back.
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
      <ul className="field-hint hint-list">
        <li>{t("files.history.hintRows")}</li>
        <li>{t("files.history.hintRollback")}</li>
        <li>{t("files.history.hintKept")}</li>
      </ul>
      {historyState.kind === "pending" ? (
        <p className="sub">{t("files.history.loading")}</p>
      ) : /* Error only when there is nothing to show: a failed background
           refetch keeps `data`, so the cached history keeps rendering. */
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
          ) : /* Error only when there is nothing to show: a failed background
               refetch keeps `data`, so the cached preview keeps rendering. */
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
  onMoveError,
  selected,
  dir,
  entries,
  totalCount,
  onSelectAll,
  onDeselectAll,
  onClearSelection,
  bulkDeleting,
  setBulkDeleting,
  bulkMoving,
  setBulkMoving,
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
  /**
   * These paths were deleted or moved: they leave the selection, and the open
   * file closes if among them.
   */
  onTaken: (paths: string[]) => void;
  onError: (error: unknown) => void;
  /** A failed bulk delete or move: it may have landed. */
  onChangeError: (error: unknown) => void;
  /** A move of the item `name` the API refused. */
  onMoveError: (error: unknown, name: string) => void;
  selected: Set<string>;
  dir: string;
  entries: DirEntry[];
  totalCount: number;
  onSelectAll: () => void;
  onDeselectAll: () => void;
  onClearSelection: () => void;
  /**
   * The selection a bulk delete or move acts on, held from the click that
   * opened its dialog: a Back or Forward while it is open clears the
   * selection, and does not change what the dialog acts on.
   */
  bulkDeleting: string[] | null;
  setBulkDeleting: (paths: string[] | null) => void;
  bulkMoving: string[] | null;
  setBulkMoving: (paths: string[] | null) => void;
}) {
  const { showToast } = useToast();
  const nextDownloadSignal = useDownloadSignal();
  const [bulkBusy, setBulkBusy] = useState(false);
  const [bulkProgress, setBulkProgress] = useState<string | null>(null);

  const bulkDelete = async (paths: string[]) => {
    const total = paths.length;
    setBulkDeleting(null);
    setBulkBusy(true);
    let done = 0;
    let failed = 0;
    let mayHaveLanded: unknown;
    // The first refusal: it shows the toast the Delete key shows.
    let refused: unknown;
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
        } else {
          refused ??= error;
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
    if (refused !== undefined) onError(refused);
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

    // Sum the selected files' sizes from the listing before any download. A
    // directory's `size` is 0 there, so it adds nothing to the sum.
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

    if (total === 1) {
      const path = paths[0];
      const base = path.split("/").at(-1) ?? path;
      const isDir = dirPaths.has(path);
      const filename = downloadName(base, isDir);
      setBulkBusy(true);
      try {
        // A directory's zip has no declared size to cap up front, so the
        // browser saves it from a minted URL instead of the tab buffering it.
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
        } else {
          onError(error);
        }
      }
      setBulkBusy(false);
      return;
    }

    // Several items: fetch each and bundle them into one ZIP. The whole
    // operation shares one abort signal, so leaving the view stops the loop.
    //
    // A directory's suffixed key can collide with a selected sibling of that
    // exact name (dir `world` next to file `world.zip`): keep the bare path so
    // neither entry overwrites the other. Derived from the selection rather
    // than the accumulated keys, so the result does not depend on fetch order.
    const zipKey = (path: string): string => {
      const key = downloadName(path, dirPaths.has(path));
      return key !== path && selected.has(key) ? path : key;
    };
    setBulkBusy(true);
    const signal = nextDownloadSignal();
    const files: Record<string, Uint8Array> = {};
    let done = 0;
    let failed = 0;
    // The first refusal: it shows the toast a row's Download shows.
    let refused: unknown;
    // The pre-check above prices directories at 0, so cap the bytes actually
    // buffered, or folders each under the per-fetch cap could together exhaust
    // the browser's memory. Each fetch may read only what remains of the cap,
    // so the item that passes it stops mid-read.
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
        const buf = new Uint8Array(await whileSessionLasts(blob.arrayBuffer()));
        fetchedBytes += buf.byteLength;
        // The full path as the key, so that no two entries share a basename's.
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
          // The running total passed the cap. Save nothing: a partial ZIP would
          // be a silent surprise. The toast names no total, which nobody knows.
          showToast(t("files.bulk.download.stopped"), "error");
          setBulkBusy(false);
          setBulkProgress(null);
          return;
        }
        failed += 1;
        if (onForbiddenCheck(error)) break;
        refused ??= error;
      }
    }

    if (done > 0) {
      const zipped = await whileSessionLasts(
        new Promise<Uint8Array<ArrayBuffer>>((resolve, reject) => {
          zip(files, (err, data) => {
            if (err) reject(err);
            else resolve(data);
          });
        }),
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
    if (refused !== undefined) onError(refused);
  };

  const bulkMove = async (selection: string[], dest: string) => {
    setBulkMoving(null);
    const target = (path: string) => {
      const name = path.split("/").at(-1) ?? path;
      return dest === "" ? name : `${dest}/${name}`;
    };
    // An item already in the folder stays where it is.
    const paths = selection.filter((path) => target(path) !== path);
    const total = paths.length;
    if (total === 0) return;
    setBulkBusy(true);
    let done = 0;
    let failed = 0;
    let mayHaveLanded: unknown;
    // The first refusal: it shows the toast a drag move shows.
    let refused: { error: unknown; name: string } | undefined;
    // Moved, or may have been: the open file closes if among them.
    const taken: string[] = [];
    for (const path of paths) {
      setBulkProgress(t("files.bulk.move.progress", { done, total }));
      try {
        await api.post(
          apiPath(
            "/api/communities/{community_id}/servers/{server_id}/files/rename",
            { community_id: communityId, server_id: serverId },
          ),
          { body: JSON.stringify({ from: path, to: target(path) }) },
        );
        done += 1;
        taken.push(path);
      } catch (error) {
        failed += 1;
        if (onForbiddenCheck(error)) break;
        if (fileChangeErrorPresentation(error) !== undefined) {
          mayHaveLanded ??= error;
          taken.push(path);
        } else {
          refused ??= { error, name: path.split("/").at(-1) ?? path };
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
    if (refused !== undefined) onMoveError(refused.error, refused.name);
    onClearSelection();
    onChanged();
    onTaken(taken);
  };

  /** Route a 403 through onForbidden; whether the error was one. */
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
  // A folder has no size in the listing, so a bulk ZIP that holds one cannot be
  // priced before the download starts. A lone folder streams through a grant
  // with no cap and needs no notice.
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
            <ActionButton
              type="button"
              className="btn sm danger"
              disabled={running || held || bulkBusy}
              title={editTooltip}
              onClick={() => setBulkDeleting(Array.from(selected))}
            >
              {t("files.bulk.delete")}
            </ActionButton>
            <ActionButton
              type="button"
              className="btn sm"
              disabled={running || bulkBusy}
              title={atRestTooltip}
              onClick={() => void bulkDownload()}
            >
              {t("files.bulk.download")}
            </ActionButton>
            <ActionButton
              type="button"
              className="btn sm"
              disabled={running || held || bulkBusy}
              title={editTooltip}
              onClick={() => setBulkMoving(Array.from(selected))}
            >
              {t("files.bulk.move")}
            </ActionButton>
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

/** The folder a move dialog's text names. The tab's paths start at the root,
 * whose own path is empty, so `/` is the root and `/world` is `world`. */
function moveDestination(text: string): string {
  return text.trim().replace(/^\/+/, "");
}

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
      hint={t("files.bulk.move.destHint")}
      value={dest}
      onChange={setDest}
      confirmLabel={t("files.bulk.move.confirm")}
      onConfirm={() => onMove(moveDestination(dest))}
      onClose={onClose}
    />
  );
}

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
      hint={t("files.bulk.move.destHint")}
      value={dest}
      onChange={setDest}
      confirmLabel={t("files.bulk.move.confirm")}
      onConfirm={() => onMove(moveDestination(dest))}
      onClose={onClose}
    />
  );
}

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
  const mounted = useMountedRef();
  // The path refused because its name is taken. Another name is the remedy, so
  // the dialog stays, and says so for as long as the field names that path.
  const [taken, setTaken] = useState<string | null>(null);
  const path = joinPath(dir, name.trim());

  const create = useMutation({
    mutationFn: (path: string) =>
      api.post(
        `${apiPath(
          "/api/communities/{community_id}/servers/{server_id}/files/directories",
          { community_id: communityId, server_id: serverId },
        )}?path=${encodeURIComponent(path)}` as never,
      ),
    onSuccess: () => {
      showToast(t("files.folderCreated"), "success");
      onCreated();
    },
    onError: (error, path) => {
      if (!isNameTaken(error)) {
        onClose();
        onError(error);
      } else if (mounted.current) {
        setTaken(path);
      } else {
        showToast(t("files.error.nameTaken"), "error");
      }
    },
  });

  return (
    <PromptDialog
      title={t("files.newFolder")}
      label={t("files.folderName")}
      error={taken === path ? t("files.error.nameTaken") : undefined}
      value={name}
      onChange={setName}
      confirmLabel={t("files.create")}
      busy={create.isPending}
      onConfirm={() => create.mutate(path)}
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
  const mounted = useMountedRef();
  const to = joinPath(parentDir(path), name.trim());
  // As in MkdirDialog.
  const [refused, setRefused] = useState<string | null>(null);

  // A name left as it was renames the path onto itself, which changes nothing.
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
      if (!isNameTaken(error)) {
        onClose();
        onError(error, taken(move));
      } else if (mounted.current) {
        setRefused(move.to);
      } else {
        showToast(t("files.error.nameTaken"), "error");
      }
    },
  });

  return (
    <PromptDialog
      title={t("files.rename")}
      label={t("files.newName")}
      error={refused === to ? t("files.error.nameTaken") : undefined}
      value={name}
      onChange={setName}
      confirmLabel={t("files.rename")}
      busy={rename.isPending}
      onConfirm={() =>
        rename.mutate({
          from: path,
          to,
        })
      }
      onClose={onClose}
    />
  );
}

function PromptDialog({
  title,
  label,
  hint,
  error,
  value,
  onChange,
  confirmLabel,
  busy,
  onConfirm,
  onClose,
}: {
  title: string;
  label: string;
  /** Text under the field, which describes it. */
  hint?: string;
  /** Why the value was refused, shown at the field. */
  error?: string;
  value: string;
  onChange: (value: string) => void;
  confirmLabel: string;
  // Disables the confirm button while the request is in flight, so a
  // double-click can't send a second one that conflicts.
  busy?: boolean;
  onConfirm: () => void;
  onClose: () => void;
}) {
  const hintId = useId();
  const errorId = useId();
  const errorProps = fieldErrorProps(error !== undefined && errorId);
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
          {...errorProps}
          aria-describedby={
            [errorProps["aria-describedby"], hint !== undefined && hintId]
              .filter(Boolean)
              .join(" ") || undefined
          }
          onChange={(e) => onChange(e.target.value)}
        />
      </label>
      {error !== undefined && (
        <FieldError id={errorId} as="p">
          {error}
        </FieldError>
      )}
      {hint !== undefined && (
        <p className="field-hint" id={hintId}>
          {hint}
        </p>
      )}
    </Modal>
  );
}

// A question that opens as soon as the dialog in front closes may open under a
// double-click on that dialog's button. The browser counts the clicks of one run,
// so a later one is not an answer.
function FirstClickOnly({ children }: { children: ReactNode }) {
  const ignoreRepeatedClick = (event: React.MouseEvent) => {
    if (event.detail > 1 && (event.target as Element).closest("button")) {
      event.stopPropagation();
    }
  };
  return (
    <div style={{ display: "contents" }} onClickCapture={ignoreRepeatedClick}>
      {children}
    </div>
  );
}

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
    <FirstClickOnly>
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
    </FirstClickOnly>
  );
}
