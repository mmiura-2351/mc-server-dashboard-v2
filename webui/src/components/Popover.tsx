import {
  type ReactNode,
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import { isComposing } from "./isComposing.ts";
import { topmostDialog } from "./Modal.tsx";

// Self-built popover primitive (WEBUI_SPEC.md 7.6 — no UI kit): a trigger
// button plus an absolutely-positioned panel that closes on outside-click and
// Escape. The panel is a sibling of the trigger inside the wrapper, so keyboard
// focus tabs straight from the trigger into it and native controls inside stay
// reachable/toggleable by keyboard. Escape restores focus to the trigger.

// Gap kept between the panel and the viewport edges (px).
export const VIEWPORT_MARGIN = 8;

/**
 * Offset (px) along one axis that keeps an open panel within the viewport at
 * both edges. `start` is the panel's un-shifted viewport coordinate on that
 * axis; this shifts it back when it would overflow the far edge, but never past
 * the near margin, and degrades to a near-margin alignment when the panel is
 * larger than the available extent (#2239 narrow-viewport overflow). The
 * popover clamps its x with it, the Files context menu its x and y (#5015).
 */
export function clampPopoverOffset(
  start: number,
  size: number,
  viewportSize: number,
  margin: number,
): number {
  const maxStart = Math.max(margin, viewportSize - margin - size);
  const target = Math.min(Math.max(start, margin), maxStart);
  return target - start;
}

interface PopoverProps {
  /** Visible content of the trigger button (may include badges/carets). */
  label: ReactNode;
  /** Stable accessible name for the trigger when `label` is decorative. */
  buttonAriaLabel?: string;
  buttonClassName?: string;
  panelClassName?: string;
  /**
   * Panel content. A function form receives a `close` callback so an action
   * inside the panel can dismiss it.
   */
  children: ReactNode | ((close: () => void) => ReactNode);
}

export function Popover({
  label,
  buttonAriaLabel,
  buttonClassName,
  panelClassName,
  children,
}: PopoverProps) {
  const [open, setOpen] = useState(false);
  const [offset, setOffset] = useState(0);
  const wrapperRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const panelRef = useRef<HTMLDivElement>(null);
  const panelId = useId();

  // Once the panel is laid out, shift it horizontally so it never overflows the
  // viewport at either edge — measured before paint (no flash), and recomputed
  // on resize while open. The panel renders left-aligned to the trigger, so the
  // clamp works from the wrapper's viewport x (#2239).
  useLayoutEffect(() => {
    if (!open) {
      return;
    }
    const reposition = () => {
      const wrapper = wrapperRef.current;
      const panel = panelRef.current;
      if (!wrapper || !panel) {
        return;
      }
      setOffset(
        clampPopoverOffset(
          wrapper.getBoundingClientRect().left,
          panel.offsetWidth,
          window.innerWidth,
          VIEWPORT_MARGIN,
        ),
      );
    };
    reposition();
    window.addEventListener("resize", reposition);
    return () => window.removeEventListener("resize", reposition);
  }, [open]);

  // While open, dismiss on an outside pointer-down or Escape. Escape also
  // returns focus to the trigger so keyboard users land back where they were.
  useEffect(() => {
    if (!open) {
      return;
    }
    const onPointerDown = (event: MouseEvent) => {
      if (!wrapperRef.current?.contains(event.target as Node)) {
        setOpen(false);
      }
    };
    const onKeyDown = (event: KeyboardEvent) => {
      // An Escape that cancels an IME conversion is the IME's (#3993).
      if (event.key !== "Escape" || isComposing(event)) {
        return;
      }
      // Escape under a modal that does not hold this popover is the modal's
      // (#3920).
      const dialog = topmostDialog();
      if (dialog !== null && !dialog.contains(wrapperRef.current)) {
        return;
      }
      // Handled, so a dialog that holds this popover stays open (#3971).
      event.preventDefault();
      setOpen(false);
      triggerRef.current?.focus();
    };
    document.addEventListener("mousedown", onPointerDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("mousedown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [open]);

  const close = () => setOpen(false);

  return (
    <div className="popover" ref={wrapperRef}>
      <button
        type="button"
        ref={triggerRef}
        className={buttonClassName}
        // No aria-haspopup: the panel is a plain content region (a checkbox
        // group in the dashboard filter's use), not a menu/listbox, so the
        // disclosure leans on aria-expanded + aria-controls instead (#2668).
        aria-expanded={open}
        aria-controls={open ? panelId : undefined}
        aria-label={buttonAriaLabel}
        onClick={() => setOpen((prev) => !prev)}
      >
        {label}
      </button>
      {open && (
        <div
          id={panelId}
          ref={panelRef}
          className={
            panelClassName ? `popover-panel ${panelClassName}` : "popover-panel"
          }
          style={{ left: offset }}
        >
          {typeof children === "function" ? children(close) : children}
        </div>
      )}
    </div>
  );
}
