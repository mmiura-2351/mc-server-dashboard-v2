import { createBrowserRouter } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { isEntryOpenedSinceLogout, setTabLoggedOut } from "./loggedOutTab.ts";

// Start a document on the current entry, as `main.tsx` does.
function load(type: NavigationTimingType) {
  vi.spyOn(performance, "getEntriesByType").mockReturnValue([
    { type } as PerformanceNavigationTiming,
  ]);
  const opened = isEntryOpenedSinceLogout();
  createBrowserRouter([{ path: "*" }]).dispose();
  return opened;
}

describe("isEntryOpenedSinceLogout (#5553)", () => {
  beforeEach(() => {
    window.history.pushState(null, "", "/communities/beta");
  });
  afterEach(() => {
    vi.restoreAllMocks();
    sessionStorage.clear();
  });

  it.each(["reload", "back_forward"] as const)(
    "still holds for a link opened afresh after a %s",
    (again) => {
      setTabLoggedOut(true);
      expect(load("navigate")).toBe(true);
      expect(load(again)).toBe(true);
    },
  );

  it("does not hold for an entry made outside the router", () => {
    setTabLoggedOut(true);
    window.location.hash = "x";
    expect(window.history.state).toBeNull();
    expect(load("reload")).toBe(false);
  });

  it("does not hold for the logout's own entry loaded from the address bar", () => {
    // The app wrote this entry's state before the logout.
    createBrowserRouter([{ path: "*" }]).dispose();
    setTabLoggedOut(true);
    // The browser says `navigate`, as for a link, and keeps the entry's state.
    expect(load("navigate")).toBe(false);
  });
});
