import { useSyncExternalStore } from "react";
import type { UploadProgress } from "../api/client.ts";
import { onSessionEnd } from "../auth/sessionEnd.ts";

/**
 * The uploads being sent, each with its own bytes, elapsed time and
 * {@link AbortSignal}, shared by every upload site. Several can run at once.
 *
 * They are held at module scope so they survive component unmount/remount cycles
 * (e.g. tab switches). React is kept in sync via `useSyncExternalStore`.
 */
export interface Upload {
  /** Aborts when the user cancels this upload or the session ends. */
  signal: AbortSignal;
  /** The {@link UploadProgress} callback handed to `postFormWithProgress`. */
  onProgress: UploadProgress;
  /** Take the upload off the list. Does nothing once it is off. */
  end: () => void;
}

/** One upload as its progress bar shows it. */
export interface UploadProgressState {
  id: number;
  name: string;
  loaded: number;
  total: number;
  percent: number;
  elapsedMs: number;
  /**
   * Abort this upload and take it off the list. `undefined` once `loaded`
   * reaches `total`, so no surface that shows the bar offers Cancel then: once
   * the whole body is sent the API runs the request to its end, so an abort
   * would only hide its outcome. A batch of requests reports its bytes so that
   * `total` is reached only by its last request's body, and its Cancel leaves a
   * request whose body is sent to its answer.
   */
  cancel: (() => void) | undefined;
}

interface UploadState {
  id: number;
  name: string;
  loaded: number;
  total: number;
  startedAt: number;
  now: number;
  cancel: () => void;
}

let uploads: readonly UploadState[] = [];
let lastId = 0;
const listeners = new Set<() => void>();

function setUploads(next: readonly UploadState[]) {
  uploads = next;
  for (const listener of listeners) {
    listener();
  }
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

function getSnapshot() {
  return uploads;
}

/**
 * Put an upload on the list, under the name its bar shows. The caller ends it.
 * For a single request, {@link trackUpload} does both. A batch reports the bytes
 * of all its requests here, and listens on `signal` to abort each request's own.
 */
export function startUpload(name: string, total: number): Upload {
  lastId += 1;
  const id = lastId;
  const controller = new AbortController();
  const startedAt = Date.now();
  const end = () => setUploads(uploads.filter((u) => u.id !== id));
  const cancel = () => {
    controller.abort();
    end();
  };
  setUploads([
    ...uploads,
    { id, name, loaded: 0, total, startedAt, now: startedAt, cancel },
  ]);
  return {
    signal: controller.signal,
    onProgress: (loaded, size) =>
      setUploads(
        uploads.map((u) =>
          u.id === id
            ? {
                ...u,
                loaded,
                // The XHR `total` is authoritative once the request is in
                // flight; keep the file-size estimate from the start when the
                // event reports an unknown size.
                total: size > 0 ? size : u.total,
                now: Date.now(),
              }
            : u,
        ),
      ),
    end,
  };
}

/** Run `send`, the request that uploads `file`, as one upload on the list. */
export async function trackUpload<T>(
  file: File,
  send: (onProgress: UploadProgress, signal: AbortSignal) => Promise<T>,
): Promise<T> {
  const upload = startUpload(file.name, file.size);
  try {
    return await send(upload.onProgress, upload.signal);
  } finally {
    upload.end();
  }
}

// The next user sees no bar of this one's uploads.
onSessionEnd(() => {
  for (const upload of uploads) {
    upload.cancel();
  }
});

/** Reset module-level state. Exported only for tests. */
export function _resetForTesting() {
  uploads = [];
}

/** The uploads being sent, in the order they were started. */
export function useUploadProgress(): UploadProgressState[] {
  return useSyncExternalStore(subscribe, getSnapshot, getSnapshot).map(
    ({ id, name, loaded, total, startedAt, now, cancel }) => ({
      id,
      name,
      loaded,
      total,
      percent:
        total > 0 ? Math.min(100, Math.round((loaded / total) * 100)) : 0,
      elapsedMs: now - startedAt,
      cancel: loaded >= total ? undefined : cancel,
    }),
  );
}
