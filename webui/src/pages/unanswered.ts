/**
 * Requests that end with no answer from the API, or that a proxy refuses before
 * they reach it (WEBUI_SPEC.md 6.3, 6.7).
 *
 * The API runs a long request, such as an import, a backup or a restore, to its
 * end when the connection is lost, so its caller must not say that it failed.
 */

import type { UploadProgress } from "../api/client.ts";

/**
 * Whether no answer came from the API: the request failed in transit (no status,
 * or 0 for an upload), or a proxy answered with an error page of its own, such as
 * the tunnel's 524 once 125 seconds pass.
 */
export function gotNoAnswer(
  status: number | undefined,
  reason: string | undefined,
): boolean {
  return (
    status === undefined ||
    status === 0 ||
    (reason === undefined && status >= 500)
  );
}

/**
 * Whether a proxy, such as the tunnel, refused the upload as too large: a 413
 * with no problem body. The API's own 413 carries a reason.
 */
export function refusedByProxy(
  status: number | undefined,
  reason: string | undefined,
): boolean {
  return status === 413 && reason === undefined;
}

/** What an upload's progress events say of its body ({@link watchBody}). */
export interface WatchedBody {
  /**
   * Whether the whole body went out: only a whole body can start the API's work.
   * False until a progress event reports every byte.
   */
  sent: boolean;
  /** Wrap the upload's progress callback, so that its events are seen here. */
  watch: (onProgress: UploadProgress) => UploadProgress;
}

/** Watch an upload of a file of `size` bytes for its last byte. */
export function watchBody(size: number): WatchedBody {
  const body: WatchedBody = {
    sent: false,
    watch: (onProgress) => (loaded, total) => {
      // Counted as the progress bar counts them.
      body.sent = loaded >= (total > 0 ? total : size);
      onProgress(loaded, total);
    },
  };
  return body;
}
