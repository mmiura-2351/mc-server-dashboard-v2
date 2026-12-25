/**
 * Session core (WEBUI_SPEC.md 7.1, AUTH_API.md).
 *
 * Owns the refresh/logout HTTP calls and the single-flight refresh mutex that
 * the API client retries 401s through. These talk to `/api/auth/*` directly
 * rather than through the typed `api` client, whose retries run on this
 * module's refresh. The refresh token rides the cookie: the copy the refresh
 * response carries in its body (AUTH_API.md 3) is ignored.
 *
 * The refresh cookie is httpOnly with `Path=/api/auth`, so the browser only
 * sends it to these endpoints, and only when `credentials` are included.
 */

import { endSession } from "./sessionEnd.ts";
import { accessTokenClaims } from "./tokenClaims.ts";
import {
  advanceAuthEpoch,
  clearAccessToken,
  getAccessToken,
  getAuthEpoch,
  setAccessToken,
} from "./tokenStore.ts";

/**
 * The React layer registers what a hard logout does to its state (reset to
 * signed-out, navigate to /login). Kept as a hook so this module stays free of
 * React and routing.
 *
 * `reason` distinguishes an involuntary expiry (a transparent refresh the
 * server rejected) from a deliberate user logout, so only the involuntary path
 * captures a return-to location and shows the "session expired" notice.
 */
export type LogoutReason = "expired";
type LogoutHandler = (reason?: LogoutReason) => void;
let onHardLogout: LogoutHandler | null = null;

export function setHardLogoutHandler(fn: LogoutHandler): void {
  onHardLogout = fn;
}

/**
 * Outcome of a refresh attempt. Wrapped in an object so that callers cannot
 * accidentally rely on truthiness — all string values would be truthy, making
 * `if (await refreshSession())` silently wrong. Callers must inspect `.status`
 * explicitly.
 *
 * - `"ok"` — access token re-established.
 * - `"auth-rejected"` — server authoritatively rejected the session (401/403).
 * - `"transient"` — network error, proxy 5xx, or garbled body; session may
 *   still be valid.
 * - `"user-changed"` — the cookie, which every tab shares, now holds another
 *   user's session: another tab signed in as them. Their token is not stored.
 * - `"superseded"` — the session ended (logout) or was replaced (sign-in)
 *   while the refresh was in flight; its outcome belonged to the old session
 *   and was discarded.
 */
export type RefreshResult = {
  status: "ok" | "auth-rejected" | "transient" | "user-changed" | "superseded";
};

/** The shared in-flight refresh, or null when none is running. */
let inFlightRefresh: Promise<RefreshResult> | null = null;

/** The epoch of the session that the user last asked to log out of. */
let logoutEpoch: number | null = null;

/**
 * Start a new authentication epoch (`tokenStore.getAuthEpoch`): logout and
 * sign-in call this, so a late response for user A can neither revive A after
 * logout nor overwrite user B's session, and a late rejection cannot log B out.
 * The in-flight refresh belongs to the old epoch, so it is dropped: a caller in
 * the new session starts its own refresh instead of joining one whose outcome
 * will be discarded.
 */
function beginEpoch(): void {
  advanceAuthEpoch();
  inFlightRefresh = null;
}

/** Auth-definitive status codes: the server says the session is dead. */
function isAuthDefinitive(status: number): boolean {
  return status === 401 || status === 403;
}

/** A refresh exchange's outcome, before any token is adopted. */
type RefreshOutcome =
  | { status: "ok"; accessToken: string }
  | { status: "auth-rejected" | "transient" };

/**
 * POST /api/auth/refresh riding the httpOnly cookie (empty JSON body). 200
 * yields the rotated access token (`"ok"`); 401/403 yield `"auth-rejected"`
 * (session is genuinely dead); network errors and other non-2xx responses
 * yield `"transient"` (session may still be valid). Stores nothing.
 */
async function requestRefresh(): Promise<RefreshOutcome> {
  let response: Response;
  try {
    response = await fetch("/api/auth/refresh", {
      method: "POST",
      credentials: "same-origin",
      headers: { "content-type": "application/json" },
      body: "{}",
    });
  } catch {
    return { status: "transient" };
  }
  if (!response.ok) {
    return {
      status: isAuthDefinitive(response.status) ? "auth-rejected" : "transient",
    };
  }
  const accessToken = await readAccessToken(response);
  if (accessToken === null) {
    // A 200 with a malformed/empty body is not an auth rejection, so treat it
    // as transient rather than forcing a hard logout.
    return { status: "transient" };
  }
  return { status: "ok", accessToken };
}

/**
 * The access token in a 200 token response body, or null when the body is not
 * JSON or does not carry a non-empty string `access_token`.
 */
async function readAccessToken(response: Response): Promise<string | null> {
  let data: unknown;
  try {
    data = await response.json();
  } catch {
    return null;
  }
  return accessTokenFromBody(data);
}

/**
 * The access token in a parsed token response body, or null when it does not
 * carry a non-empty string `access_token`. Login and registration run the typed
 * client's `/api/auth/login` body through this before signing in, since the
 * client only casts the body.
 */
export function accessTokenFromBody(data: unknown): string | null {
  if (typeof data !== "object" || data === null || !("access_token" in data)) {
    return null;
  }
  const accessToken = data.access_token;
  return typeof accessToken === "string" && accessToken !== ""
    ? accessToken
    : null;
}

/**
 * Run one refresh exchange and store the rotated access token on success,
 * unless the session changed while it was in flight.
 */
async function doRefresh(): Promise<RefreshResult> {
  const epoch = getAuthEpoch();
  const outcome = await requestRefresh();
  if (epoch !== getAuthEpoch()) {
    return { status: "superseded" };
  }
  if (outcome.status === "ok") {
    if (isAnotherUsers(outcome.accessToken)) {
      return { status: "user-changed" };
    }
    setAccessToken(outcome.accessToken);
  }
  return { status: outcome.status };
}

/** Whether `token` is of another user than the token held. */
function isAnotherUsers(token: string): boolean {
  const user = userOfTab();
  return user !== undefined && accessTokenClaims(token).sub !== user;
}

/** The id of the user whose token is held. */
function userOfTab(): string | undefined {
  const held = getAccessToken();
  return held === null ? undefined : accessTokenClaims(held).sub;
}

/**
 * POST /api/auth/session: the non-rotating bootstrap. Exchanges the httpOnly
 * refresh cookie for a fresh access token WITHOUT rotating the refresh token,
 * so a page load / F5 cannot race an in-flight rotation and leave a revoked
 * predecessor cookie in the jar. Rotation stays on the in-session
 * `/api/auth/refresh` path (`refreshSession`). 200 stores the access token and
 * resolves `"signed-in"`; any failure resolves `"signed-out"`. If the session
 * changed (logout or sign-in) while the probe was in flight, its result belongs
 * to the old session: nothing is stored and it resolves `"superseded"`, which
 * the caller must not apply.
 *
 * A 401 here is the documented "no session" signal (the normal state on /login
 * and after logout), not an error: it must resolve signed-out silently, never
 * `console.error`/throw. The browser still emits its own "Failed to load
 * resource: ... 401" line for the non-2xx response; that line is native and
 * cannot be suppressed from JS.
 */
export async function restoreSession(): Promise<
  "signed-in" | "signed-out" | "superseded"
> {
  const epoch = getAuthEpoch();
  const accessToken = await requestSessionToken();
  if (epoch !== getAuthEpoch()) {
    return "superseded";
  }
  if (accessToken === null) {
    return "signed-out";
  }
  setAccessToken(accessToken);
  return "signed-in";
}

/** POST /api/auth/session: the access token on a 200, else null. */
async function requestSessionToken(): Promise<string | null> {
  let response: Response;
  try {
    response = await fetch("/api/auth/session", {
      method: "POST",
      credentials: "same-origin",
    });
  } catch {
    return null;
  }
  if (!response.ok) {
    return null;
  }
  // A 200 with a malformed/empty body is a failed restore (null), so the
  // bootstrap resolves signed-out rather than rejecting.
  return readAccessToken(response);
}

/**
 * Single-flight refresh: all concurrent callers (e.g. several requests that
 * 401ed at once) share one in-flight `/api/auth/refresh`, so they never send
 * the same refresh token twice; the API takes a rotated one again only within
 * its reuse grace window (AUTH_API.md 4). Resolves `{ status: "ok" }` when the
 * session was re-established, `{ status: "auth-rejected" }` when the server
 * says it is dead, `{ status: "transient" }` on network/proxy errors, or
 * `{ status: "superseded" }` when the session changed while it was in flight.
 * The flight is scoped to one session: a new epoch drops it (`beginEpoch`), so
 * only same-session callers ever share it.
 */
export function refreshSession(): Promise<RefreshResult> {
  if (inFlightRefresh === null) {
    const flight: Promise<RefreshResult> = doRefresh().finally(() => {
      // A newer session may have started its own flight meanwhile; keep it.
      if (inFlightRefresh === flight) {
        inFlightRefresh = null;
      }
    });
    inFlightRefresh = flight;
  }
  return inFlightRefresh;
}

/**
 * The refresh the API client retries 401s through. On an auth-definitive
 * rejection (401/403) it drives a hard logout and reports false, and so it does
 * when the refresh answered for another user, as a logout: the next sign-in is
 * by whoever is there, so nothing says that this session expired. On a
 * transient failure (network error, 5xx) it reports false WITHOUT logging out,
 * so the original request surfaces its own error and the session survives for
 * a later retry. On success it reports true to trigger a request retry.
 *
 * `requestEpoch` is the authentication epoch the failed request was sent in.
 * If that session has ended — before the refresh, or at any point until its
 * result is acted on here — it reports false and does nothing else: the
 * request belonged to a session that no longer exists, so it must neither be
 * retried as the new user nor log the new user out. The epoch is re-checked in
 * the same synchronous step as the logout, because the result crosses `await`
 * boundaries on its way back from the shared refresh. A true result is only
 * valid in that epoch: the caller re-checks it right before retrying.
 */
export async function refreshForRetry(requestEpoch: number): Promise<boolean> {
  if (requestEpoch !== getAuthEpoch()) {
    return false;
  }
  const { status } = await refreshSession();
  if (requestEpoch !== getAuthEpoch()) {
    return false;
  }
  if (status === "auth-rejected") {
    hardLogout("expired");
  } else if (status === "user-changed") {
    hardLogout();
  }
  return status === "ok";
}

/**
 * Hard logout (WEBUI_SPEC.md 7.1): tell the API to revoke + clear the cookie
 * (idempotent 204), drop the in-memory token, and reset the React session
 * state. The server call is best-effort — local state is reset regardless.
 *
 * It names this tab's user: the cookie, which every tab shares, may be of
 * another one, who has signed in in another tab since and stays signed in.
 */
export async function logout(): Promise<void> {
  const epoch = getAuthEpoch();
  logoutEpoch = epoch;
  try {
    await fetch("/api/auth/logout", {
      method: "POST",
      credentials: "same-origin",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ user_id: userOfTab() }),
    });
  } catch {
    // Best-effort: a failed/blocked logout call still ends the local session.
  }
  // That session may have ended while the call ran, as a logout (`hardLogout`),
  // and another begun.
  if (epoch !== getAuthEpoch()) {
    return;
  }
  hardLogout();
}

/**
 * Drop local credentials and reset React state without an API round-trip. A
 * `reason` is forwarded to the React handler so an involuntary expiry can be
 * told apart from a deliberate logout; an absent reason is a deliberate logout.
 * So is an expiry that comes while the user's own logout is still on its way.
 * Ends the authentication epoch, so nothing still in flight can revive the
 * session, and the session's toasts, upload and requests with it
 * (`sessionEnd.ts`).
 */
export function hardLogout(reason?: LogoutReason): void {
  const asked = logoutEpoch === getAuthEpoch();
  beginEpoch();
  clearAccessToken();
  endSession();
  onHardLogout?.(asked ? undefined : reason);
}

/**
 * Adopt the access token issued by a fresh /api/auth/login (a registration
 * signs in through it too). Starts a new authentication epoch, so a response
 * still in flight from an earlier session can never replace this one or log it
 * out.
 */
export function signIn(accessToken: string): void {
  beginEpoch();
  setAccessToken(accessToken);
}

/**
 * Reset this module's state for tests. The injected hard-logout handler and the
 * in-flight refresh are module-level singletons that otherwise survive across
 * the cases of a file; a leftover handler bound to an unmounted render makes a
 * later logout navigate a stale router. Tests call this per case to isolate.
 */
export function resetForTesting(): void {
  onHardLogout = null;
  inFlightRefresh = null;
}
