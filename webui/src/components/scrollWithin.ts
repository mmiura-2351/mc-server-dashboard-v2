// Scrolls `scroller` alone, and only as far as it takes to show `nodes`, from
// the top of the highest to the bottom of the lowest. Chromium makes the target
// of `scrollIntoView` the place the next Tab goes on from, so that would move
// the user from where they were to a node.
export function scrollWithin(
  scroller: HTMLElement,
  ...nodes: HTMLElement[]
): void {
  const rects = nodes.map((node) => node.getBoundingClientRect());
  const top = Math.min(...rects.map((rect) => rect.top));
  const bottom = Math.max(...rects.map((rect) => rect.bottom));
  const view = scroller.getBoundingClientRect();
  if (top < view.top) {
    scroller.scrollTop += top - view.top;
  } else if (bottom > view.bottom) {
    scroller.scrollTop += bottom - view.bottom;
  }
}
