/**
 * The end of a session (WEBUI_SPEC.md 7.1): what holds state of the signed-in
 * user drops it here, and a request of that session never settles, so none of
 * its callbacks act on the login page or in the next user's session. Kept free
 * of the session core, so the API client can use it without an import cycle.
 */

const listeners = new Set<() => void>();
let sessionsEnded = 0;

/** Run `listener` whenever a session ends. Returns the unsubscribe function. */
export function onSessionEnd(listener: () => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

/** Only the session core calls this. */
export function endSession(): void {
  sessionsEnded += 1;
  for (const listener of listeners) {
    listener();
  }
}

/** `request`, sent in this step, as long as its session lasts: once that has
 * ended the result never settles. A sign-in ends no session. */
export async function whileSessionLasts<T>(request: Promise<T>): Promise<T> {
  const session = sessionsEnded;
  try {
    return await request;
  } finally {
    if (session !== sessionsEnded) {
      await new Promise<never>(() => {});
    }
  }
}
