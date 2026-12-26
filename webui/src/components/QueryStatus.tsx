import type { ReactNode } from "react";

/**
 * The line that says how a read stands (WEBUI_SPEC.md 7.4): loading, empty, or
 * how much it found. Keep it mounted from the loading text to the outcome, with
 * the list beside it: a screen reader announces a change inside a status region,
 * but not reliably a region that is inserted with its text.
 */
export function QueryStatus({
  of,
  hidden = false,
  children,
}: {
  /** What was read, such as the search text. Two reads that end in the same
   *  words are announced apart when it differs. */
  of?: string;
  /** For an outcome the page already shows, such as a count beside its list. */
  hidden?: boolean;
  children: ReactNode;
}) {
  return (
    <p className={hidden ? "visually-hidden" : "sub"} role="status">
      <span key={of}>{children}</span>
    </p>
  );
}
