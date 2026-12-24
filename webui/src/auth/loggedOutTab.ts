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
  return tabLoggedOutAt() !== null;
}

/** The logout the tab is after, which a return target stored since carries. */
export function tabLoggedOutAt(): string | null {
  return sessionStorage.getItem(KEY);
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
 * The browser says so only to the first document of the entry, whose state is
 * then empty. It also says `navigate` for the address bar's reload of an entry,
 * which keeps its state. A reload, or a Back from another site, reads the answer
 * from the entry's state. Call this before the router starts, which writes that
 * state.
 *
 * A browser that does not report how the page was loaded counts as not opened
 * since: the sign-in then lands on the default page.
 */
export function isEntryOpenedSinceLogout(): boolean {
  const loggedOutAt = sessionStorage.getItem(KEY);
  if (loggedOutAt === null) return false;
  const [load] = (performance.getEntriesByType?.("navigation") ??
    []) as PerformanceNavigationTiming[];
  if (load?.type === "navigate" && window.history.state === null) {
    window.history.replaceState({ openedAfterLogoutAt: loggedOutAt }, "");
  }
  return window.history.state?.openedAfterLogoutAt === loggedOutAt;
}
