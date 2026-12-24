// Route shapes for the authenticated shell (WEBUI_SPEC.md Section 5).
//
// The dashboard lives under a community scope (`/communities/:cid`), so the
// concrete landing depends on which community is active. Login, register and
// the brand link go to LANDING_PATH, a community-agnostic route that resolves
// the active community and redirects to its dashboard (Landing in App.tsx).

/** Community-agnostic post-sign-in landing; resolves to the active dashboard. */
export const LANDING_PATH = "/";

/**
 * The router state of the /login entry a logout leads to. It is kept with the
 * history entry, so a reload of the login page still knows of the logout, while
 * a page opened afresh has none.
 */
export const LOGGED_OUT_STATE = { loggedOut: true };

/** Whether a history entry's router state is {@link LOGGED_OUT_STATE}. */
export function isLoggedOutState(state: unknown): boolean {
  return (state as { loggedOut?: unknown } | null)?.loggedOut === true;
}

/** The dashboard route for a given community. */
export function dashboardPath(communityId: string): string {
  return `/communities/${communityId}`;
}

// The location RequireAuth stashes in router state when it bounces a signed-out
// deep link to /login. Resolve it to a same-app path (path + query + hash);
// ignore anything without a usable pathname, so a stale or externally-crafted
// state can never redirect off-app — it just falls back to LANDING_PATH.
export function postLoginPath(from: unknown): string {
  if (from !== null && typeof from === "object" && "pathname" in from) {
    const { pathname, search, hash } = from as Record<string, unknown>;
    // Accept only a single leading "/" followed by a non-"/"/non-"\" char (or
    // the bare root). Rejecting "//" and "/\" closes a protocol-relative
    // open-redirect: a path like "//evil.com" would otherwise resolve
    // off-origin once navigate() runs.
    if (typeof pathname === "string" && /^\/(?![/\\])/.test(pathname)) {
      const rest = [search, hash].filter((part) => typeof part === "string");
      return `${pathname}${rest.join("")}`;
    }
  }
  return LANDING_PATH;
}

// Auth routes never make a useful return-to target: capturing /login as `next`
// would loop the user back to the login page after sign-in.
const AUTH_PATHS = ["/login", "/register"];

/**
 * Validate a `?next=…` return-to target for the session-expiry flow.
 *
 * The value is the user's location at involuntary hard logout (path + query +
 * hash). It is attacker-influenceable — anyone can craft a /login?next=… link —
 * so before navigate() ever sees it we accept ONLY a same-origin in-app
 * relative path: a single leading "/" followed by a non-"/"/non-"\" char (or
 * the bare root). That rejects absolute URLs ("https://evil.com"), scheme URIs
 * ("javascript:alert(1)"), and the protocol-relative forms browsers resolve
 * off-origin ("//evil.com", "/\\evil.com"). It also rejects any value the URL
 * parser would strip characters from before resolving it: a tab, LF or CR
 * anywhere, or a C0 control or space at the end. Otherwise the parser resolves
 * a string other than the one checked here, and "/\t/evil.com" means
 * "//evil.com". The auth routes are rejected too so a return target never loops
 * back to /login. Returns the validated path (query + hash preserved) or null
 * when it is unusable.
 */
export function safeNextPath(raw: unknown): string | null {
  if (
    typeof raw !== "string" ||
    !/^\/(?![/\\])/.test(raw) ||
    /[\t\n\r]/.test(raw) ||
    raw.charCodeAt(raw.length - 1) <= 0x20
  ) {
    return null;
  }
  const path = raw.split(/[?#]/, 1)[0];
  if (AUTH_PATHS.includes(path)) {
    return null;
  }
  return raw;
}

/**
 * Build the /login URL an involuntary hard logout navigates to. Carries
 * `reason=expired` so the login page can explain the logout, and a validated
 * `next` (path + query + hash of where the user was) so sign-in returns them
 * there. An unusable location (e.g. an auth route) yields `next`-less
 * /login?reason=expired, so the user still sees the notice but lands on the
 * default after sign-in.
 */
export function expiredLoginPath(location: {
  pathname: string;
  search: string;
  hash: string;
}): string {
  const params = new URLSearchParams({ reason: "expired" });
  const next = safeNextPath(
    `${location.pathname}${location.search}${location.hash}`,
  );
  if (next !== null) {
    params.set("next", next);
  }
  return `/login?${params.toString()}`;
}
