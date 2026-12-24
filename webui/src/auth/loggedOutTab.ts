/**
 * Whether the last session in this tab ended by a logout.
 *
 * The next user of the tab may be another one, so until they sign in, no page
 * of the last session becomes the return target. The mark is in
 * `sessionStorage`: it has to outlive a reload, on whichever page that happens.
 */

const KEY = "mcsd.loggedOut";

export function isTabLoggedOut(): boolean {
  return sessionStorage.getItem(KEY) !== null;
}

export function setTabLoggedOut(loggedOut: boolean): void {
  if (loggedOut) {
    sessionStorage.setItem(KEY, "1");
  } else {
    sessionStorage.removeItem(KEY);
  }
}
