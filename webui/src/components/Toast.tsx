import {
  createContext,
  type FocusEvent,
  type ReactNode,
  useCallback,
  useContext,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { onSessionEnd } from "../auth/sessionEnd.ts";
import { getLanguage, type Language, t } from "../i18n/index.ts";
import { isFocusVisible } from "./focusVisible.ts";
import { isComposing } from "./isComposing.ts";
import { setToastZone, topmostDialog } from "./Modal.tsx";

// Self-built toast primitive (WEBUI_SPEC.md Section 7.4 / 7.6 — no UI kit).
// API errors and success notices surface here; variants tint the left edge.

export type ToastVariant = "success" | "error";

interface Toast {
  id: number;
  message: string;
  // The UI language the message is in: it stays so when the user switches.
  language: Language;
  // The API's own words under the message, such as which archive member was
  // refused: fixed English text, shown as it is and never translated.
  detail: string | undefined;
  variant: ToastVariant;
  // What the toast is about, such as a server's id; a repeat collapses only
  // into a toast with the same scope.
  scope: string | undefined;
  // Times this error was raised while showing; a repeat collapses into it.
  count: number;
  // Order of the last raise, newest highest; the stack cap drops the lowest.
  raisedAt: number;
}

// The toasts showing, and how many errors the cap has dropped since the stack
// last held none: the "+N more" marker (WEBUI_SPEC.md Section 7.4). One state,
// so a raise updates both at once.
interface Stack {
  toasts: Toast[];
  dropped: number;
}

const EMPTY_STACK: Stack = { toasts: [], dropped: 0 };

interface ToastContextValue {
  showToast: (
    message: string,
    variant: ToastVariant,
    scope?: string,
    detail?: string,
  ) => void;
}

const ToastContext = createContext<ToastContextValue | null>(null);

// WEBUI_SPEC.md Section 7.4: an error toast stays until it is dismissed; any
// other closes after 2 s plus 100 ms per character, clamped to 3.2-12 s.
// Characters, not words, since Japanese has no word breaks.
const AUTO_DISMISS_BASE_MS = 2000;
const AUTO_DISMISS_PER_CHAR_MS = 100;
const AUTO_DISMISS_MIN_MS = 3200;
const AUTO_DISMISS_MAX_MS = 12000;

// WEBUI_SPEC.md Section 7.4: at most this many toasts of each kind show at
// once, so a timed toast never pushes out an error, nor an error a timed toast.
const MAX_ERROR_TOASTS = 3;
const MAX_TIMED_TOASTS = 2;

// `main` takes no focus on its own: it is made focusable just to take this
// focus, and stops being so once focus leaves it, so a later click in the page
// does not land on it.
function focusMain(options: FocusOptions) {
  const main = document.querySelector("main");
  if (main === null) {
    return;
  }
  main.tabIndex = -1;
  main.addEventListener("blur", () => main.removeAttribute("tabindex"), {
    once: true,
  });
  main.focus(options);
}

function autoDismissMs(message: string): number {
  const scaled =
    AUTO_DISMISS_BASE_MS + AUTO_DISMISS_PER_CHAR_MS * message.length;
  return Math.min(AUTO_DISMISS_MAX_MS, Math.max(AUTO_DISMISS_MIN_MS, scaled));
}

// Makes room for one more toast of `variant`'s kind: once that kind is full,
// its oldest toast goes. The other kind is never touched.
function makeRoom(toasts: Toast[], variant: ToastVariant): Toast[] {
  const isError = variant === "error";
  const kind = toasts.filter(
    (toast) => (toast.variant === "error") === isError,
  );
  if (kind.length < (isError ? MAX_ERROR_TOASTS : MAX_TIMED_TOASTS)) {
    return toasts;
  }
  const oldest = kind.reduce((a, b) => (b.raisedAt < a.raisedAt ? b : a));
  return toasts.filter((toast) => toast !== oldest);
}

export function ToastProvider({ children }: { children: ReactNode }) {
  const [{ toasts, dropped }, setStack] = useState<Stack>(EMPTY_STACK);
  useEffect(() => onSessionEnd(() => setStack(EMPTY_STACK)), []);
  const raisesRef = useRef(0);
  const zoneRef = useRef<HTMLDivElement>(null);
  // The pointer or keyboard focus anywhere in the zone pauses every countdown,
  // so no toast closes, or slides, out from under the one being read.
  const [hovered, setHovered] = useState(false);
  const [focused, setFocused] = useState(false);
  // The element focus came into the stack from, to hand it back to.
  const returnFocusRef = useRef<HTMLElement | null>(null);

  // An open modal's focus trap runs on through the stack (WEBUI_SPEC.md 7.4).
  useLayoutEffect(() => {
    setToastZone(zoneRef.current);
    return () => setToastZone(null);
  }, []);

  // WEBUI_SPEC.md 7.4: a toast removed while it holds focus, dismissed, timed
  // out or dropped by the cap, hands focus on to the next toast, else the one
  // before, else back where focus came from, else to the open modal or `main`.
  // Never to the page body.
  //
  // Only keyboard focus moves on through the stack. Focus a click or a tap
  // left goes straight back, so a key pressed next cannot dismiss another
  // toast unread, and without scrolling to where it goes: that user was not
  // looking there.
  const handOffFocus = useCallback((node: HTMLElement) => {
    const active = document.activeElement;
    const keyboard = active !== null && isFocusVisible(active);
    // Toasts only: the "+N more" marker beside them has no button, and React
    // may already have placed it next to the toast that goes.
    const stack = [...(node.parentElement?.children ?? [])].filter((child) =>
      child.classList.contains("toast"),
    );
    const at = stack.indexOf(node);
    const neighbour = (stack[at + 1] ?? stack[at - 1])?.querySelector("button");
    if (keyboard && neighbour) {
      neighbour.focus();
      return;
    }
    const options = { preventScroll: !keyboard };
    // Focus leaves the stack here, so where it came from is used up. It is
    // never taken back behind an open modal.
    const returnTo = returnFocusRef.current;
    returnFocusRef.current = null;
    const dialog = topmostDialog();
    const back = dialog === null || dialog.contains(returnTo) ? returnTo : null;
    for (const target of [back, dialog]) {
      if (target) {
        target.focus(options);
        if (document.activeElement === target) {
          return;
        }
      }
    }
    focusMain(options);
  }, []);

  // A toast removed while it holds focus or sits under the pointer takes them
  // out of the zone without a blur or mouseleave reaching it. Re-read focus
  // whenever the stack changes, and drop hover once the zone is empty.
  useEffect(() => {
    setFocused(keyboardFocusIn(zoneRef.current));
    if (toasts.length === 0) {
      setHovered(false);
    }
  }, [toasts]);

  // The marker stays until the last error showing is dismissed.
  const dismiss = useCallback((id: number) => {
    setStack((prev) => {
      const toasts = prev.toasts.filter((toast) => toast.id !== id);
      const anyError = toasts.some((toast) => toast.variant === "error");
      return { toasts, dropped: anyError ? prev.dropped : 0 };
    });
  }, []);

  const showToast = useCallback(
    (
      message: string,
      variant: ToastVariant,
      scope?: string,
      detail?: string,
    ) => {
      raisesRef.current += 1;
      const raisedAt = raisesRef.current;
      // A new toast takes its raise's number as its id: unique, where two
      // raises in one millisecond share a timestamp.
      const id = raisedAt;
      const language = getLanguage();
      setStack((prev) => {
        const same =
          variant === "error"
            ? prev.toasts.find(
                (toast) =>
                  toast.variant === "error" &&
                  toast.message === message &&
                  toast.detail === detail &&
                  toast.scope === scope,
              )
            : undefined;
        if (same !== undefined) {
          // Updated in place, not moved, so a focused dismiss button keeps
          // focus.
          return {
            ...prev,
            toasts: prev.toasts.map((toast) =>
              toast === same
                ? { ...toast, count: toast.count + 1, raisedAt }
                : toast,
            ),
          };
        }
        const kept = makeRoom(prev.toasts, variant);
        const droppedError =
          variant === "error" && kept.length < prev.toasts.length;
        return {
          toasts: [
            ...kept,
            {
              id,
              message,
              language,
              detail,
              variant,
              scope,
              count: 1,
              raisedAt,
            },
          ],
          dropped: prev.dropped + (droppedError ? 1 : 0),
        };
      });
    },
    [],
  );

  const value = useMemo<ToastContextValue>(() => ({ showToast }), [showToast]);

  return (
    <ToastContext.Provider value={value}>
      {children}
      {/* biome-ignore lint/a11y/noStaticElementInteractions: the pointer and focus here only pause the countdowns; each toast's dismiss button is the control. */}
      <div
        ref={zoneRef}
        className="toast-zone"
        // Pointer, not mouse, events: a tap fires mouseover with no mouseout to
        // follow, which would leave the stack paused; a touch pointer leaves as
        // the finger lifts.
        onPointerEnter={() => setHovered(true)}
        onPointerLeave={() => setHovered(false)}
        onFocus={(event) => {
          setFocused(keyboardFocusIn(event.currentTarget));
          if (relatedIsOutside(event)) {
            returnFocusRef.current = event.relatedTarget;
          }
        }}
        // Focus gone to another element has left the stack, so a later visit
        // that comes from nothing, as after a click on the page, returns to
        // the fallback. Gone to nothing, as the window loses focus, it has not.
        onBlur={(event) => {
          setFocused(false);
          if (relatedIsOutside(event)) {
            returnFocusRef.current = null;
          }
        }}
      >
        {/* At the top, where the dropped errors were. It takes no focus. */}
        {dropped > 0 && (
          <div role="status" className="toast-more">
            <span aria-hidden="true">
              {t("common.toastMore", { count: dropped })}
            </span>
            <span className="visually-hidden">
              {t("common.toastDropped", { count: dropped })}
            </span>
          </div>
        )}
        {toasts.map((toast) => (
          <ToastItem
            key={toast.id}
            toast={toast}
            paused={hovered || focused}
            onDismiss={dismiss}
            onRemoveFocused={handOffFocus}
          />
        ))}
      </div>
    </ToastContext.Provider>
  );
}

// Whether keyboard focus is in `zone`. The focus a click or a tap leaves on a
// button shows no ring, and holds neither the countdowns nor the scroll
// (WEBUI_SPEC.md 7.4).
function keyboardFocusIn(zone: Element | null): boolean {
  const active = document.activeElement;
  return (
    active !== null && zone?.contains(active) === true && isFocusVisible(active)
  );
}

// Whether the other end of a focus move within the zone is an element outside
// it: where focus came from on focus, where it went on blur.
function relatedIsOutside(
  event: FocusEvent<HTMLElement>,
): event is FocusEvent<HTMLElement> & { relatedTarget: HTMLElement } {
  return (
    event.relatedTarget instanceof HTMLElement &&
    !event.currentTarget.contains(event.relatedTarget)
  );
}

// Scrolls the stack alone, and only as far as it takes to show `node`. Chromium
// makes the target of `scrollIntoView` the place the next Tab goes on from, so
// that would move the user from where they were to the toast.
function scrollStackTo(node: HTMLElement) {
  const stack = node.parentElement;
  if (stack === null) {
    return;
  }
  const toast = node.getBoundingClientRect();
  const view = stack.getBoundingClientRect();
  if (toast.top < view.top) {
    stack.scrollTop += toast.top - view.top;
  } else if (toast.bottom > view.bottom) {
    stack.scrollTop += toast.bottom - view.bottom;
  }
}

// One toast. A timed toast counts down only while not `paused`, and resumes
// with the time left. The role alone makes it a live region: an explicit
// aria-live on top double-announces in VoiceOver.
function ToastItem({
  toast,
  paused,
  onDismiss,
  onRemoveFocused,
}: {
  toast: Toast;
  paused: boolean;
  onDismiss: (id: number) => void;
  onRemoveFocused: (node: HTMLElement) => void;
}) {
  const isError = toast.variant === "error";
  const remainingRef = useRef(autoDismissMs(toast.message));
  const ref = useRef<HTMLDivElement>(null);
  const messageId = useId();
  // Read at removal, so a new callback never re-runs the cleanup below on a
  // toast that is still showing.
  const onRemoveFocusedRef = useRef(onRemoveFocused);
  onRemoveFocusedRef.current = onRemoveFocused;

  // A layout effect's cleanup runs while the node is still in the document,
  // so focus is handed on before the browser would drop it to the body. It
  // runs once, at removal.
  useLayoutEffect(() => {
    const node = ref.current;
    return () => {
      if (node?.contains(document.activeElement)) {
        onRemoveFocusedRef.current(node);
      }
    };
  }, []);

  // A toast raised, or raised again, comes into view in case the stack
  // overflows and scrolls; not while keyboard focus is in the stack, so a
  // focused toast is not scrolled away.
  // biome-ignore lint/correctness/useExhaustiveDependencies: `toast.raisedAt` marks a raise; re-run on each one, and only then.
  useEffect(() => {
    const node = ref.current;
    if (node !== null && !keyboardFocusIn(node.parentElement)) {
      scrollStackTo(node);
    }
  }, [toast.raisedAt]);

  useEffect(() => {
    if (isError || paused) {
      return;
    }
    const startedAt = performance.now();
    const timer = setTimeout(() => onDismiss(toast.id), remainingRef.current);
    return () => {
      clearTimeout(timer);
      remainingRef.current -= performance.now() - startedAt;
    };
  }, [isError, paused, toast.id, onDismiss]);

  return (
    <div
      ref={ref}
      role={isError ? "alert" : "status"}
      className={`toast ${toast.variant}`}
    >
      <span id={messageId} className="toast-message" lang={toast.language}>
        {toast.message}
        {toast.detail !== undefined && (
          <span className="toast-detail" lang="en">
            {toast.detail}
          </span>
        )}
      </span>
      {toast.count > 1 && (
        <span className="toast-count">
          <span aria-hidden="true">{toast.count}</span>
          <span className="visually-hidden">
            {t("common.toastRepeated", { count: toast.count })}
          </span>
        </span>
      )}
      <button
        type="button"
        className="toast-dismiss"
        aria-label={t("common.close")}
        aria-describedby={messageId}
        onClick={() => onDismiss(toast.id)}
        onKeyDown={(event) => {
          // Stop here: Modal and Popover close on an Escape that reaches the
          // document. One that cancels an IME conversion is the IME's.
          if (event.key === "Escape" && !isComposing(event.nativeEvent)) {
            event.stopPropagation();
            onDismiss(toast.id);
          }
        }}
      >
        ×
      </button>
    </div>
  );
}

export function useToast(): ToastContextValue {
  const value = useContext(ToastContext);
  if (value === null) {
    throw new Error("useToast must be used within a ToastProvider");
  }
  return value;
}
