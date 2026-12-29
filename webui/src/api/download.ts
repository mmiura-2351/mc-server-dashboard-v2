/**
 * Authenticated file download via fetch + blob (WEBUI_SPEC.md 7.1).
 *
 * These endpoints authenticate with a Bearer access token that lives in memory,
 * never in storage, so a plain `<a href>` / `window.location` to one of them
 * cannot carry the credential — the request would arrive unauthenticated. So
 * the file is fetched with the Authorization header set, read as a Blob, and
 * saved by clicking a synthesised anchor at an object URL.
 *
 * This is separate from the JSON {@link api} client: that client parses every
 * body as JSON, which a binary file is not. The trade-off is that the whole
 * file buffers in memory before the save prompt, so a body over
 * {@link MAX_DOWNLOAD_BYTES} is refused: before a byte is read when the
 * response declares its `Content-Length`, else by {@link readCappedBlob}'s byte
 * counter.
 *
 * The multi-GB archives do not take this path: a backup archive, the server
 * export ZIP and a directory saved on its own as a ZIP each mint a short-lived
 * self-authenticating URL instead (`POST …/backups/{id}/download-grant`,
 * `POST …/export/download-grant` and `POST …/files/download-grant?path=…`) and
 * hand it to {@link saveUrlAs}, so the browser streams the bytes to disk
 * without the tab reading them.
 */

import { whileSessionLasts } from "../auth/sessionEnd.ts";
import { getAccessToken, getAuthEpoch } from "../auth/tokenStore.ts";
import { ApiError, getRefresher } from "./client.ts";

/** Maximum download size (512 MiB), the API's cap on an uploaded file. */
export const MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024;

/**
 * Thrown when a download exceeds its byte limit ({@link MAX_DOWNLOAD_BYTES}
 * unless the caller passes a smaller one). `size` is the declared length, or
 * the bytes read by the time the limit was passed.
 */
export class DownloadTooLargeError extends Error {
  readonly size: number;
  constructor(size: number) {
    super(`Download too large: ${size} bytes`);
    this.name = "DownloadTooLargeError";
    this.size = size;
  }
}

/**
 * Fetch `path` with the current access token, whatever the status of the
 * answer.
 */
async function fetchDownload(
  path: string,
  signal?: AbortSignal,
): Promise<Response> {
  const token = getAccessToken();
  return fetch(path, {
    method: "GET",
    credentials: "same-origin",
    headers: token != null ? { authorization: `Bearer ${token}` } : {},
    signal,
  });
}

/**
 * True for the `AbortError` DOMException fetch rejects with when its signal
 * aborts. Callers use it to swallow intentional cancellations instead of
 * surfacing them as user-visible errors. Matched by name, not `instanceof`: not
 * every runtime puts `Error.prototype` on DOMException's chain (jsdom does
 * not).
 */
export function isAbortError(error: unknown): boolean {
  return (
    typeof error === "object" &&
    error !== null &&
    (error as { name?: unknown }).name === "AbortError"
  );
}

/**
 * Fetch a file as a {@link Blob} with auth + transparent 401 refresh. Throws
 * {@link ApiError} on a non-2xx response, so callers can branch on it as they
 * do with the JSON client. An aborted `signal` rejects with the fetch
 * `AbortError` (see {@link isAbortError}). A body over `maxBytes` throws
 * {@link DownloadTooLargeError}; the bulk ZIP passes what remains of its
 * aggregate cap, so the item that passes it is not read to its end. A download
 * whose session has ended never settles, as in the JSON client.
 */
export function fetchFileBlob(
  path: string,
  signal?: AbortSignal,
  maxBytes = MAX_DOWNLOAD_BYTES,
): Promise<Blob> {
  return whileSessionLasts(requestFileBlob(path, signal, maxBytes));
}

async function requestFileBlob(
  path: string,
  signal: AbortSignal | undefined,
  maxBytes: number,
): Promise<Blob> {
  const epoch = getAuthEpoch();
  let response = await fetchDownload(path, signal);

  // Transparent refresh: a 401 means the access token expired. Run the shared
  // single-flight refresh (registered by the session layer) and retry once,
  // only while the download's session is still current — mirroring the JSON
  // client's behaviour (`request` in client.ts).
  const currentRefresher = getRefresher();
  if (response.status === 401 && currentRefresher !== null) {
    const refreshed = await currentRefresher(epoch);
    if (refreshed && epoch === getAuthEpoch()) {
      response = await fetchDownload(path, signal);
    }
  }

  if (!response.ok) {
    throw new ApiError(response.status, await readProblem(response));
  }

  // Guard against OOM: a declared Content-Length over the cap rejects up front,
  // without reading a byte.
  const cl = response.headers.get("content-length");
  if (cl !== null) {
    const size = Number(cl);
    if (size > maxBytes) {
      await response.body?.cancel();
      throw new DownloadTooLargeError(size);
    }
  }

  return readCappedBlob(response, maxBytes);
}

/**
 * Buffer `response`'s body as a Blob, aborting past `maxBytes`.
 *
 * The header check above cannot stand alone: a chunked response declares no
 * length, so it would otherwise buffer unbounded. The API streams a directory
 * download so: a zip built incrementally, with no Content-Length at all
 * (`files.py` `download_file`). Counting bytes as they arrive caps every
 * response, whatever it declares, at the cost of one extra copy (the chunk
 * list) over `response.blob()`.
 */
async function readCappedBlob(
  response: Response,
  maxBytes: number,
): Promise<Blob> {
  if (response.body === null) return response.blob();

  const reader = response.body.getReader();
  const chunks: Uint8Array<ArrayBuffer>[] = [];
  let received = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    received += value.byteLength;
    if (received > maxBytes) {
      // Stop pulling and release the connection: the bytes already read are
      // dropped with `chunks`, and the rest is never transferred.
      await reader.cancel();
      throw new DownloadTooLargeError(received);
    }
    chunks.push(value);
  }
  return new Blob(chunks, {
    type: response.headers.get("content-type") ?? "",
  });
}

/**
 * Save `url` as a file named `filename` by clicking a synthesised anchor.
 *
 * The `download` attribute only applies same-origin, which every URL handed
 * here is (WEBUI_SPEC.md 7.7).
 */
export function saveUrlAs(url: string, filename: string): void {
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
}

export async function downloadFile(
  path: string,
  filename: string,
  signal?: AbortSignal,
): Promise<void> {
  const blob = await fetchFileBlob(path, signal);
  const url = URL.createObjectURL(blob);
  saveUrlAs(url, filename);
  // Defer the revoke so the click-initiated download has the object URL when it
  // actually fetches; revoking synchronously can race the save in some browsers.
  setTimeout(() => URL.revokeObjectURL(url), 0);
}

/**
 * Best-effort parse of an error body as RFC 9457 problem+json so the thrown
 * {@link ApiError} carries `reason` (e.g. 409 server_unsettled). A non-JSON or
 * unreadable body yields `undefined`, matching the JSON client's posture.
 */
async function readProblem(response: Response): Promise<unknown> {
  try {
    const text = await response.text();
    return text.length > 0 ? JSON.parse(text) : undefined;
  } catch {
    return undefined;
  }
}
