/**
 * Thin typed fetch helper over the generated OpenAPI {@link paths}.
 *
 * The UI is same-origin with the API (WEBUI_SPEC.md 7.7): in development the
 * Vite dev server proxies the API paths to a local API, in production the API
 * serves the built SPA. So requests use relative paths, and there is no base
 * URL and no CORS here, by design.
 *
 * It is not a generated runtime: one request function, and call sites typed
 * against the generated `paths`.
 *
 * On top of that it carries the session plumbing (WEBUI_SPEC.md 7.1): it
 * attaches the in-memory access token as a Bearer credential and, on a 401 from
 * a non-auth endpoint -- or the 413 `credential_required_for_body` the API
 * answers a large body sent without a valid credential to a route that reads
 * the body before it checks the caller -- performs a single-flight refresh and
 * retries the request once. Before it sends a body past the API's anonymous
 * limit with an access token that has expired or is about to, it refreshes
 * first. The refresh itself is owned by the session layer and registered here,
 * so the client does not depend on it. A request whose session has ended never
 * settles.
 */

import { whileSessionLasts } from "../auth/sessionEnd.ts";
import { accessTokenClaims } from "../auth/tokenClaims.ts";
import { getAccessToken, getAuthEpoch } from "../auth/tokenStore.ts";
import { ANONYMOUS_MAX_REQUEST_BODY_BYTES, utf8ByteLength } from "./limits.ts";
import type { paths } from "./schema";

/** Paths that declare the given HTTP method in the generated schema. */
type PathsWith<M extends string> = {
  [P in keyof paths]: paths[P] extends Record<M, unknown> ? P : never;
}[keyof paths];

/** Successful (2xx) status codes the schema emitter writes as literal keys. */
type SuccessStatus = 200 | 201 | 202 | 203 | 204 | 205 | 206;

/** The typed JSON response body for a successful (2xx) operation, if any. */
type JsonResponse<Op> = Op extends { responses: infer R }
  ? R[Extract<keyof R, SuccessStatus>] extends infer Success
    ? Success extends { content: { "application/json": infer B } }
      ? B
      : undefined
    : unknown
  : unknown;

/** The operation object for a given path + method. */
type Op<P extends keyof paths, M extends string> = M extends keyof paths[P]
  ? paths[P][M]
  : never;

/** Shape of an RFC 9457 `application/problem+json` body (AUTH_API.md 2). */
interface ProblemDetails {
  reason?: string;
  permission?: string;
  permissions?: string[];
  key?: string;
  worker_state?: string;
  detail?: string;
  server_id?: string;
  plugins?: NamedPlugin[];
}

/** A plugin row a 409 `plugin_jar_missing` names. */
export interface NamedPlugin {
  id: string;
  display_name: string;
}

/**
 * Pull a string-valued member out of a problem+json body. The UI branches on
 * `reason` and renders the members some reasons carry — `permission` on a 403
 * denial, `key` on a 422 `platform_managed_key` refusal, `worker_state` on a
 * lifecycle 503 `worker_unavailable`, a start's 503 `no_eligible_worker` and
 * its 409 `pinned_worker_unavailable` (AUTH_API.md 2) — branches on whether
 * a held stop's 503 carries a `detail`, and opens the server that the 503 of an
 * unfinished create or import names in `server_id`; anything that is not a
 * problem+json object yields `undefined`.
 */
function readProblemString(
  body: unknown,
  key: keyof ProblemDetails,
): string | undefined {
  if (typeof body === "object" && body !== null) {
    const value = (body as ProblemDetails)[key];
    if (typeof value === "string") {
      return value;
    }
  }
  return undefined;
}

/** The `permissions` list of a 403 `permission_ceiling` body. */
function readPermissions(body: unknown): string[] | undefined {
  if (typeof body !== "object" || body === null) {
    return undefined;
  }
  const value = (body as ProblemDetails).permissions;
  return Array.isArray(value) ? value : undefined;
}

/** The `plugins` list of a client-modpack download's 409 `plugin_jar_missing`. */
function readPlugins(body: unknown): NamedPlugin[] | undefined {
  if (typeof body !== "object" || body === null) {
    return undefined;
  }
  const value = (body as ProblemDetails).plugins;
  return Array.isArray(value) ? value : undefined;
}

export class ApiError extends Error {
  /** RFC 9457 `reason` extension member, when the body is problem+json. */
  readonly reason: string | undefined;
  /**
   * The `permission` extension member of a 403: the missing permission code
   * (AUTH_API.md 2). Undefined when the body carries none.
   */
  readonly permission: string | undefined;
  /**
   * The `permissions` extension member of a 403 `permission_ceiling`: the codes
   * the refused change would confer and the caller does not hold. Undefined when
   * the body carries none.
   */
  readonly permissions: string[] | undefined;
  /**
   * The `key` extension member naming the platform-managed `server.properties`
   * key a 422 `platform_managed_key` refusal was raised for; undefined on other
   * responses.
   */
  readonly key: string | undefined;
  /**
   * The `worker_state` extension member a start, stop or restart adds to a 503
   * `worker_unavailable` — `not_connected` or `no_answer` — and a start adds to
   * a 409 `pinned_worker_unavailable` — `not_connected`, `draining` or `full` —
   * and to a 503 `no_eligible_worker` — `not_connected`, `draining`,
   * `at_server_cap` or `insufficient_memory`;
   * undefined when the API cannot tell, and on other responses.
   */
  readonly workerState: string | undefined;
  /**
   * The RFC 9457 `detail` member. The API words it in English only, so the UI
   * renders it only under the Files and Backups `invalid_archive` messages, a
   * backup restore's `backup_unreadable` message and the JAR GC's
   * `store_not_owned` message, as it is. Of the lifecycle 503s, only a stop of
   * a server held by a refused final snapshot carries one, and the UI branches
   * on that. Undefined when the body omits it.
   */
  readonly detail: string | undefined;
  /**
   * The `server_id` extension member a create or import adds to a 503
   * `seed_failed` or `bedrock_port_range_exhausted`: the server it created,
   * whose creation did not finish. Undefined when the body carries none.
   */
  readonly serverId: string | undefined;
  /**
   * The `plugins` extension member a client-modpack download adds to a 409
   * `plugin_jar_missing`: every plugin whose jar is missing. Undefined when the
   * body carries none.
   */
  readonly plugins: NamedPlugin[] | undefined;

  constructor(
    readonly status: number,
    readonly body: unknown,
  ) {
    super(`API request failed with status ${status}`);
    this.name = "ApiError";
    this.reason = readProblemString(body, "reason");
    this.permission = readProblemString(body, "permission");
    this.permissions = readPermissions(body);
    this.key = readProblemString(body, "key");
    this.workerState = readProblemString(body, "worker_state");
    this.detail = readProblemString(body, "detail");
    this.serverId = readProblemString(body, "server_id");
    this.plugins = readPlugins(body);
  }
}

/**
 * The session layer registers a single-flight refresh here. It takes the
 * authentication epoch the failed request was sent in and resolves true when
 * that session's access token was re-established, false otherwise (a hard
 * logout, a transient failure, or a session that has since ended), so the
 * client can decide whether to retry. A true result is only valid in that
 * epoch: callers re-check `getAuthEpoch()` in the same synchronous step as the
 * retry, since the session can change while the result is being delivered. Kept
 * as an injected hook to avoid a client -> session import cycle.
 */
type Refresher = (requestEpoch: number) => Promise<boolean>;
let refresher: Refresher | null = null;

export function setRefresher(fn: Refresher): void {
  refresher = fn;
}

export function getRefresher(): Refresher | null {
  return refresher;
}

/**
 * Reset the injected refresher for tests. It is a module-level singleton that
 * otherwise survives across the cases of a file; clearing it per case keeps the
 * 401-retry path from invoking a stale refresher left by an earlier render.
 */
export function resetForTesting(): void {
  refresher = null;
}

function isAuthPath(path: string): boolean {
  return path.startsWith("/api/auth/");
}

/**
 * Whether a `content-type` header declares a JSON type the API uses: regular
 * `application/json` or RFC 9457 `application/problem+json` (AUTH_API.md 2).
 * Anything else (an HTML proxy/LB error page) is treated as non-JSON.
 */
function isJsonContentTypeHeader(contentType: string | null): boolean {
  return /\bapplication\/(problem\+)?json\b/i.test(contentType ?? "");
}

/**
 * The `reason` of the 413 the API answers a body past 64 KiB that carries no
 * valid credential (SECURITY.md Section 5): an expired access token, as far as
 * this client is concerned. The route's own cap is a different reason
 * (`request_too_large`, `file_too_large`, ...) and is not retried.
 */
export const CREDENTIAL_REQUIRED_FOR_BODY = "credential_required_for_body";

/**
 * Whether an answer means the access token must be refreshed: a 401, or the
 * 413 {@link CREDENTIAL_REQUIRED_FOR_BODY}, read from its problem `body`.
 * Either is retried once after a refresh. Every body this client sends can be
 * sent again -- a JSON string or a FormData -- so the retry needs nothing but
 * the original request.
 */
function asksForRefresh(
  status: number,
  contentType: string | null,
  body: string,
): boolean {
  if (status === 401) {
    return true;
  }
  if (status !== 413 || !isJsonContentTypeHeader(contentType)) {
    return false;
  }
  try {
    return (
      readProblemString(JSON.parse(body), "reason") ===
      CREDENTIAL_REQUIRED_FOR_BODY
    );
  } catch {
    return false;
  }
}

/**
 * How close to its expiry an access token is refreshed before a large body is
 * sent with it: room for the request to reach the API, and for clock skew.
 */
const EXPIRY_MARGIN_SECONDS = 30;

/**
 * The body's size as sent, near enough: a JSON string's UTF-8 bytes, a
 * FormData's parts without their multipart envelope. A body that crosses the
 * limit by its envelope alone is still caught by the 413 retry.
 */
function bodySize(body: BodyInit | null | undefined): number {
  if (typeof body === "string") {
    return utf8ByteLength(body);
  }
  if (body instanceof FormData) {
    let size = 0;
    for (const [, value] of body) {
      size += typeof value === "string" ? utf8ByteLength(value) : value.size;
    }
    return size;
  }
  return 0;
}

/**
 * Whether to refresh before sending `body`: it is past the API's anonymous
 * limit and the access token has expired or is about to. Such a body would be
 * refused 413 `credential_required_for_body`, and an upload refused while still
 * being sent can reach the browser as a dropped connection rather than as that
 * answer, so the retry on it would never run. The retry stays as the backstop:
 * a token that is not a JWT, or a refresh that failed, is sent as it is.
 * Synchronous, so a request that needs no refresh is sent in the caller's own
 * step.
 */
function refreshesBeforeSending(
  url: string,
  body: BodyInit | null | undefined,
): boolean {
  const token = getAccessToken();
  if (
    refresher === null ||
    token === null ||
    isAuthPath(url) ||
    bodySize(body) <= ANONYMOUS_MAX_REQUEST_BODY_BYTES
  ) {
    return false;
  }
  const expiry = accessTokenClaims(token).exp;
  return (
    expiry !== undefined && expiry - EXPIRY_MARGIN_SECONDS <= Date.now() / 1000
  );
}

function isJsonContentType(response: Response): boolean {
  return isJsonContentTypeHeader(response.headers.get("content-type"));
}

async function rawRequest(
  method: string,
  path: string,
  init?: RequestInit,
): Promise<Response> {
  const token = getAccessToken();
  // A FormData body is multipart: leave the content-type unset so the browser
  // adds it with the generated boundary. Everything else is JSON.
  const isFormData = init?.body instanceof FormData;
  return fetch(path, {
    ...init,
    method,
    credentials: "same-origin",
    headers: {
      ...(init?.body != null && !isFormData
        ? { "content-type": "application/json" }
        : {}),
      ...(token != null ? { authorization: `Bearer ${token}` } : {}),
      ...init?.headers,
    },
  });
}

async function request<P extends keyof paths, M extends string>(
  method: M,
  path: P,
  init?: RequestInit,
): Promise<JsonResponse<Op<P, M>>> {
  const httpMethod = method.toUpperCase();
  const url = path as string;

  // The session the request is sent under (rawRequest reads its token in this
  // same synchronous step).
  const epoch = getAuthEpoch();
  if (refreshesBeforeSending(url, init?.body)) {
    await refresher?.(epoch);
    // A session that ended meanwhile gets the 401 the request would have met:
    // it never goes out under another session.
    if (epoch !== getAuthEpoch()) {
      throw new ApiError(401, undefined);
    }
  }
  let response = await rawRequest(httpMethod, url, init);

  // Transparent refresh: a 401 from a non-auth endpoint, or a large body
  // refused for want of a credential, means the access token expired. Run the
  // shared single-flight refresh and retry once. The /api/auth/* endpoints
  // surface their own answers untouched (no refresh on the refresh). The retry
  // happens only while the request's session is still current, so a request
  // never replays under a different user.
  if (
    refresher !== null &&
    !isAuthPath(url) &&
    asksForRefresh(
      response.status,
      response.headers.get("content-type"),
      // Only a 413 is read here; a clone leaves the body for the parse below.
      response.status === 413 ? await response.clone().text() : "",
    )
  ) {
    const refreshed = await refresher(epoch);
    if (refreshed && epoch === getAuthEpoch()) {
      response = await rawRequest(httpMethod, url, init);
    }
    // A 401 on the retried request is surfaced as an ApiError, not as a hard
    // logout: the refresh has just shown that the session is valid.
  }

  // Only trust the body as JSON when the server says so. A non-JSON body — an
  // HTML 502/504 from the dev proxy or an LB error page — must surface as a
  // typed ApiError carrying the status, never as a raw SyntaxError leaking to
  // the caller.
  const text = await response.text();
  const jsonBody = isJsonContentType(response);
  let body: unknown;
  if (jsonBody && text.length > 0) {
    try {
      body = JSON.parse(text);
    } catch {
      // A JSON content-type whose body is unparseable: fall through to the
      // failure paths below with a body-less ApiError rather than throwing raw.
    }
  }

  if (!response.ok) {
    throw new ApiError(response.status, body);
  }

  // A 2xx that should carry JSON but did not (wrong content-type or
  // unparseable) is a typed failure too, not a SyntaxError.
  if (text.length > 0 && body === undefined) {
    throw new ApiError(response.status, undefined);
  }
  return body as JsonResponse<Op<P, M>>;
}

/** Reports upload progress in bytes; `total` is 0 when the size is unknown. */
export type UploadProgress = (loaded: number, total: number) => void;

/**
 * True for the `AbortError` DOMException that {@link sendForm} rejects with
 * when its signal fires. Callers use it to swallow intentional cancellations —
 * an explicit cancel is not a user-visible error. Matches the same shape as the
 * fetch-side `isAbortError` in `download.ts`.
 */
export function isUploadAbortError(error: unknown): boolean {
  return (
    typeof error === "object" &&
    error !== null &&
    (error as { name?: unknown }).name === "AbortError"
  );
}

/**
 * One XHR attempt: POST a FormData body, emitting upload progress through
 * `onProgress`. Resolves the raw {@link XMLHttpRequest} once it loads (any
 * status) and rejects only on a transport-level failure — the status branching
 * (JSON parse, refresh, ApiError) is the caller's job, mirroring how `request`
 * inspects a fetch `Response`.
 *
 * When `signal` is provided and fires, the request is aborted and the promise
 * rejects with an `AbortError` DOMException.
 */
function sendForm(
  url: string,
  body: FormData,
  onProgress?: UploadProgress,
  signal?: AbortSignal,
): Promise<XMLHttpRequest> {
  if (signal?.aborted) {
    return Promise.reject(
      new DOMException("The operation was aborted.", "AbortError"),
    );
  }
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", url);
    // Matches the fetch path's `credentials: "same-origin"`.
    xhr.withCredentials = true;
    const token = getAccessToken();
    if (token != null) {
      xhr.setRequestHeader("authorization", `Bearer ${token}`);
    }
    // A FormData body is multipart: leave content-type unset so the browser adds
    // it with the generated boundary (same rule as the fetch path).
    if (onProgress !== undefined) {
      xhr.upload.onprogress = (event) => {
        onProgress(event.loaded, event.lengthComputable ? event.total : 0);
      };
    }
    xhr.onload = () => resolve(xhr);
    xhr.onerror = () => reject(new ApiError(0, undefined));
    xhr.onabort = () =>
      reject(new DOMException("The operation was aborted.", "AbortError"));
    if (signal !== undefined) {
      signal.addEventListener("abort", () => xhr.abort(), { once: true });
    }
    xhr.send(body);
  });
}

/**
 * Multipart POST with real-time upload progress, on XHR because fetch cannot
 * surface bytes-uploaded progress. It runs the FormData body through the same
 * auth, single-flight refresh, and typed error/JSON handling as
 * {@link request}.
 */
export function postFormWithProgress<P extends PathsWith<"post">>(
  path: P,
  body: FormData,
  onProgress?: UploadProgress,
  signal?: AbortSignal,
): Promise<JsonResponse<Op<P, "post">>> {
  return whileSessionLasts(requestUpload(path, body, onProgress, signal));
}

async function requestUpload<P extends PathsWith<"post">>(
  path: P,
  body: FormData,
  onProgress?: UploadProgress,
  signal?: AbortSignal,
): Promise<JsonResponse<Op<P, "post">>> {
  const url = path as string;
  const epoch = getAuthEpoch();
  if (refreshesBeforeSending(url, body)) {
    await refresher?.(epoch);
    // As in `request`: never sent under another session.
    if (epoch !== getAuthEpoch()) {
      throw new ApiError(401, undefined);
    }
  }
  let xhr = await sendForm(url, body, onProgress, signal);

  // Transparent refresh, mirroring `request`: a 401 from a non-auth endpoint,
  // or an upload refused for want of a credential, means the access token
  // expired — refresh once and retry the upload (a FormData is sent again
  // whole), only while the upload's session is still current.
  if (
    refresher !== null &&
    !isAuthPath(url) &&
    asksForRefresh(
      xhr.status,
      xhr.getResponseHeader("content-type"),
      xhr.responseText,
    )
  ) {
    const refreshed = await refresher(epoch);
    if (refreshed && epoch === getAuthEpoch()) {
      xhr = await sendForm(url, body, onProgress, signal);
    }
  }

  const text = xhr.responseText;
  const jsonBody = isJsonContentTypeHeader(
    xhr.getResponseHeader("content-type"),
  );
  let parsed: unknown;
  if (jsonBody && text.length > 0) {
    try {
      parsed = JSON.parse(text);
    } catch {
      // Fall through to the failure paths with a body-less ApiError.
    }
  }

  const ok = xhr.status >= 200 && xhr.status < 300;
  if (!ok) {
    throw new ApiError(xhr.status, parsed);
  }
  if (text.length > 0 && parsed === undefined) {
    throw new ApiError(xhr.status, undefined);
  }
  return parsed as JsonResponse<Op<P, "post">>;
}

export const api = {
  get: <P extends PathsWith<"get">>(path: P, init?: RequestInit) =>
    whileSessionLasts(request("get", path, init)),
  post: <P extends PathsWith<"post">>(path: P, init?: RequestInit) =>
    whileSessionLasts(request("post", path, init)),
  put: <P extends PathsWith<"put">>(path: P, init?: RequestInit) =>
    whileSessionLasts(request("put", path, init)),
  patch: <P extends PathsWith<"patch">>(path: P, init?: RequestInit) =>
    whileSessionLasts(request("patch", path, init)),
  delete: <P extends PathsWith<"delete">>(path: P, init?: RequestInit) =>
    whileSessionLasts(request("delete", path, init)),
};
