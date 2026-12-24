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

function logOutAt(time: number) {
  vi.setSystemTime(time);
  setTabLoggedOut(true);
}

describe("isEntryOpenedSinceLogout (#5553)", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    window.history.pushState(null, "", "/communities/beta");
  });
  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
    sessionStorage.clear();
  });

  it.each(["reload", "back_forward"] as const)(
    "still holds for a link opened afresh after a %s",
    (again) => {
      logOutAt(1000);
      expect(load("navigate")).toBe(true);
      expect(load(again)).toBe(true);
    },
  );

  it("does not hold for an entry made outside the router", () => {
    logOutAt(1000);
    window.location.hash = "x";
    expect(window.history.state).toBeNull();
    expect(load("reload")).toBe(false);
  });

  it("does not hold for a link opened before the logout", () => {
    logOutAt(1000);
    load("navigate");
    logOutAt(2000);
    expect(load("back_forward")).toBe(false);
  });
});
