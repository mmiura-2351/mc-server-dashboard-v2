// Scrolls `scroller` alone, and only as far as it takes to show `node`.
// Chromium makes the target of `scrollIntoView` the place the next Tab goes on
// from, so that would move the user from where they were to `node`.
export function scrollWithin(scroller: HTMLElement, node: HTMLElement): void {
  const target = node.getBoundingClientRect();
  const view = scroller.getBoundingClientRect();
  if (target.top < view.top) {
    scroller.scrollTop += target.top - view.top;
  } else if (target.bottom > view.bottom) {
    scroller.scrollTop += target.bottom - view.bottom;
  }
}
