import {
  type KeyboardEvent,
  type ReactNode,
  type RefObject,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import { ActionButton } from "./ActionControl.tsx";
import { isComposing } from "./isComposing.ts";
import { topmostDialog } from "./Modal.tsx";
import { clampPopoverOffset, VIEWPORT_MARGIN } from "./Popover.tsx";

// An item's click closes the menu under the pointer, so the rest of a double
// click on the item, its second click and its dblclick, would land on whatever
// lay under it, as the button of the row below. Both carry a click count of 2
// or more: they are dropped before any handler sees them, up to the dblclick or
// a click that starts a new count.
function dropRestOfDoubleClick() {
  const drop = (event: MouseEvent) => {
    if (event.detail >= 2) {
      event.preventDefault();
      event.stopPropagation();
    }
    if (event.detail < 2 || event.type === "dblclick") {
      document.removeEventListener("click", drop, true);
      document.removeEventListener("dblclick", drop, true);
    }
  };
  document.addEventListener("click", drop, true);
  document.addEventListener("dblclick", drop, true);
}

export interface MenuButtonItem {
  /** Visible text. Type-ahead matches its first letter. */
  label: string;
  /** Accessible name, where the visible text alone does not say enough. */
  ariaLabel?: string;
  /** Classes added to the item's `btn sm`, e.g. "danger". */
  className?: string;
  onSelect: () => void;
}

// A button that opens a menu of actions (WEBUI_SPEC.md 7.6: self-built).
//
// The menu follows the WAI-ARIA menu-button keyboard pattern: a roving tabindex
// (only the active item is tabbable), arrow keys / Home / End move focus,
// type-ahead jumps to the next item by first letter, Enter/Space activates, and
// Escape closes and returns focus to the trigger. Activating an item closes the
// menu and returns focus to the trigger before the item runs. The menu opens
// under the trigger, shifted sideways to stay inside the window.
export function MenuButton({
  triggerRef,
  label,
  ariaLabel,
  className,
  disabled,
  items,
}: {
  triggerRef: RefObject<HTMLButtonElement | null>;
  label: ReactNode;
  ariaLabel?: string;
  className: string;
  disabled: boolean;
  items: readonly MenuButtonItem[];
}) {
  const [open, setOpen] = useState(false);
  // Index of the focused menu item while open; drives the roving tabindex.
  const [active, setActive] = useState(0);
  const [offset, setOffset] = useState(0);
  const ref = useRef<HTMLSpanElement>(null);
  const panelRef = useRef<HTMLSpanElement>(null);
  const itemRefs = useRef<(HTMLButtonElement | null)[]>([]);

  const close = () => {
    setOpen(false);
    triggerRef.current?.focus();
  };
  const activate = (item: MenuButtonItem) => {
    close();
    item.onSelect();
  };

  // Once the menu is laid out, shift it so it does not overflow the window at
  // either edge, as the Popover does: measured before paint, and again on a
  // resize while open.
  useLayoutEffect(() => {
    if (!open) {
      return;
    }
    const reposition = () => {
      const wrapper = ref.current;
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

  // Move focus to the menu item once open/active settles, so opening with a key
  // lands focus on the right entry and arrow keys keep DOM focus in step.
  useLayoutEffect(() => {
    if (open) {
      itemRefs.current[active]?.focus();
    }
  }, [open, active]);

  // Close the menu on a click outside it or on Escape, with document listeners
  // attached only while open. Escape returns focus to the trigger so keyboard
  // users are not stranded; the per-item handler below also catches it, and
  // marks it handled without stopping its propagation, so this is the
  // fallback for an Escape pressed while focus is outside the menu.
  useEffect(() => {
    if (!open) {
      return;
    }
    const onClick = (event: MouseEvent) => {
      if (!ref.current?.contains(event.target as Node)) {
        setOpen(false);
      }
    };
    const onKeyDown = (event: globalThis.KeyboardEvent) => {
      // Escape under an open modal closes the modal, not this menu. One that
      // cancels an IME conversion is the IME's.
      if (
        event.key === "Escape" &&
        topmostDialog() === null &&
        !isComposing(event)
      ) {
        // Handled, so the Files tab's listener leaves the Escape alone even
        // when it runs once the menu has closed.
        event.preventDefault();
        setOpen(false);
        triggerRef.current?.focus();
      }
    };
    document.addEventListener("click", onClick);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("click", onClick);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [open, triggerRef]);

  // Open from the trigger via the keyboard: Enter/Space/Down focus the first
  // item, Up focuses the last (WAI-ARIA menu-button pattern).
  const onTriggerKeyDown = (event: KeyboardEvent<HTMLButtonElement>) => {
    if (
      event.key === "Enter" ||
      event.key === " " ||
      event.key === "ArrowDown"
    ) {
      event.preventDefault();
      setActive(0);
      setOpen(true);
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      setActive(items.length - 1);
      setOpen(true);
    }
  };

  const onItemKeyDown = (
    event: KeyboardEvent<HTMLButtonElement>,
    i: number,
  ) => {
    // A key the IME is composing with is the IME's.
    if (isComposing(event.nativeEvent)) {
      return;
    }
    switch (event.key) {
      case "ArrowDown":
        event.preventDefault();
        setActive((i + 1) % items.length);
        break;
      case "ArrowUp":
        event.preventDefault();
        setActive((i - 1 + items.length) % items.length);
        break;
      case "Home":
        event.preventDefault();
        setActive(0);
        break;
      case "End":
        event.preventDefault();
        setActive(items.length - 1);
        break;
      case "Escape":
        event.preventDefault();
        close();
        break;
      case "Enter":
      case " ":
        event.preventDefault();
        activate(items[i]);
        break;
      default: {
        // Type-ahead: jump to the next item whose label starts with the key. A
        // letter with Ctrl, Meta or Alt is the browser's shortcut, as Ctrl+F's
        // find.
        if (
          event.key.length !== 1 ||
          event.ctrlKey ||
          event.metaKey ||
          event.altKey
        ) {
          return;
        }
        const key = event.key.toLowerCase();
        const match = items.findIndex((item) =>
          item.label.toLowerCase().startsWith(key),
        );
        if (match !== -1) {
          event.preventDefault();
          setActive(match);
        }
      }
    }
  };

  return (
    <span className="menu-button" ref={ref}>
      <ActionButton
        ref={triggerRef}
        type="button"
        className={className}
        disabled={disabled}
        onClick={() => {
          setActive(0);
          setOpen((v) => !v);
        }}
        onKeyDown={onTriggerKeyDown}
        aria-haspopup="menu"
        aria-expanded={open}
        aria-label={ariaLabel}
      >
        {label}
      </ActionButton>
      {open && (
        <span
          ref={panelRef}
          className="menu-panel"
          role="menu"
          style={{ left: offset }}
        >
          {items.map((item, i) => (
            <button
              key={item.label}
              ref={(el) => {
                itemRefs.current[i] = el;
              }}
              type="button"
              role="menuitem"
              tabIndex={active === i ? 0 : -1}
              className={item.className ? `btn sm ${item.className}` : "btn sm"}
              aria-label={item.ariaLabel}
              disabled={disabled}
              onClick={(event) => {
                // A click from the pointer counts its clicks; the keyboard's,
                // zero.
                if (event.detail > 0) {
                  dropRestOfDoubleClick();
                }
                activate(item);
              }}
              onKeyDown={(event) => onItemKeyDown(event, i)}
            >
              {item.label}
            </button>
          ))}
        </span>
      )}
    </span>
  );
}
