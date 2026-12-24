/**
 * Whether the last session in this tab ended by a logout.
 *
 * The next user of the tab may be another one, so until they sign in, no page
 * of the last session becomes the return target. The mark is in
 * `sessionStorage`: it has to outlive a reload, on whichever page that happens.
 * Its value is the time of the logout, which tells one logout from another.
 */

const KEY = "mcsd.loggedOut";

export function isTabLoggedOut(): boolean {
  return sessionStorage.getItem(KEY) !== null;
}

export function setTabLoggedOut(loggedOut: boolean): void {
  if (loggedOut) {
    sessionStorage.setItem(KEY, String(Date.now()));
  } else {
    sessionStorage.removeItem(KEY);
  }
}

/**
 * Whether the page's history entry was opened since that logout: by a link
 * opened afresh, and not by the last session or from inside the app.
 *
 * The browser says so only to the first document of the entry. A reload, or a
 * Back from another site, reads it from the entry's state. Call this before the
 * first navigation, which replaces that state.
 */
export function isEntryOpenedSinceLogout(): boolean {
  const loggedOutAt = sessionStorage.getItem(KEY);
  if (loggedOutAt === null) return false;
  const [load] = performance.getEntriesByType(
    "navigation",
  ) as PerformanceNavigationTiming[];
  if (load?.type === "navigate") {
    window.history.replaceState(
      { ...window.history.state, openedAfterLogoutAt: loggedOutAt },
      "",
    );
  }
  return window.history.state?.openedAfterLogoutAt === loggedOutAt;
}
