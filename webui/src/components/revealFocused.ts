import { isFocusVisible } from "./focusVisible.ts";

// A ref for a box that scrolls its table sideways. Chromium scrolls such a box
// to a control that Tab focuses only when the control is out of view entirely,
// so a control the box's edge cuts stays cut. On focus this scrolls the box
// sideways just far enough to show the whole control; the page does not move.
// Focus that a click leaves behind is left alone, so the table does not jump
// under the pointer.
export function revealFocused(
  box: HTMLElement | null,
): (() => void) | undefined {
  if (box === null) {
    return undefined;
  }
  const reveal = (event: FocusEvent) => {
    const target = event.target;
    if (!(target instanceof Element) || !isFocusVisible(target)) {
      return;
    }
    const left = box.getBoundingClientRect().left + box.clientLeft;
    const right = left + box.clientWidth;
    const control = target.getBoundingClientRect();
    if (control.left < left) {
      box.scrollLeft = Math.floor(box.scrollLeft - (left - control.left));
    } else if (control.right > right) {
      // A control wider than the box shows from its start.
      const by = Math.min(control.right - right, control.left - left);
      box.scrollLeft = Math.ceil(box.scrollLeft + by);
    }
  };
  box.addEventListener("focusin", reveal);
  return () => box.removeEventListener("focusin", reveal);
}
