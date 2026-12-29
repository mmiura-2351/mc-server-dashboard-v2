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

/** `work`, started in this step, as long as its session lasts: once that has
 * ended the result never settles. A sign-in ends no session.
 *
 * The API client holds every request to this. A page does it for any other work
 * it waits for before a save, a request or a message, such as building a ZIP. */
export async function whileSessionLasts<T>(work: Promise<T>): Promise<T> {
  const session = sessionsEnded;
  try {
    return await work;
  } finally {
    if (session !== sessionsEnded) {
      await new Promise<never>(() => {});
    }
  }
}
