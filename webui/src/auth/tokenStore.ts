/**
 * In-memory access-token store (WEBUI_SPEC.md 7.1).
 *
 * The short-lived access token lives in module state only — never
 * localStorage/sessionStorage, where an injected script could read it — so it
 * is dropped on reload (the session is then re-established from the httpOnly
 * refresh cookie). The refresh token is not stored here: it rides the cookie.
 */

let accessToken: string | null = null;

export function getAccessToken(): string | null {
  return accessToken;
}

// Listeners notified when the held token is replaced by a different one, as on
// a refresh (WEBUI_SPEC.md 7.1). The WS layer subscribes to reconnect with the
// fresh token without reaching into the session core. A plain Set keeps this
// dependency-free and one-directional.
const rotationListeners = new Set<() => void>();

/**
 * Subscribe to access-token rotations. The callback fires after the token is
 * replaced with a different value (not on a no-op re-set, and not on clear).
 * Returns an unsubscribe function.
 */
export function onAccessTokenRotation(listener: () => void): () => void {
  rotationListeners.add(listener);
  return () => {
    rotationListeners.delete(listener);
  };
}

export function setAccessToken(token: string): void {
  const rotated = accessToken !== null && accessToken !== token;
  accessToken = token;
  if (rotated) {
    for (const listener of rotationListeners) {
      listener();
    }
  }
}

export function clearAccessToken(): void {
  accessToken = null;
}

/**
 * The authentication epoch: which local session the token belongs to. The
 * session core advances it on logout and sign-in (`session.ts`). Anything that
 * acts on an authentication result across an `await` — a refresh adopting a
 * token, a refresh rejection logging out, a 401 retry, the bootstrap setting
 * status — records the epoch it started in and acts only if it is still current
 * at that moment, so a late result for one session never touches the next one.
 */
let authEpoch = 0;

export function getAuthEpoch(): number {
  return authEpoch;
}

/** Start a new authentication epoch. Only the session core calls this. */
export function advanceAuthEpoch(): void {
  authEpoch += 1;
}
