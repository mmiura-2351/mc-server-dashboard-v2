/**
 * Session context (WEBUI_SPEC.md 7.1).
 *
 * Exposes the minimal signed-in state and a logout action. On mount it
 * bootstraps the session from the httpOnly refresh cookie; while that is in
 * flight the status is "bootstrapping" so guards can hold rendering instead of
 * bouncing a returning user to /login.
 */

import { useQueryClient } from "@tanstack/react-query";
import {
  createContext,
  type ReactNode,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { useLocation, useNavigate } from "react-router";
import { setRefresher } from "../api/client.ts";
import { expiredLoginPath } from "../routes.ts";
import { isTabLoggedOut, setTabLoggedOut } from "./loggedOutTab.ts";
import {
  type LogoutReason,
  logout as logoutSession,
  refreshForRetry,
  restoreSession,
  setHardLogoutHandler,
  signIn as signInSession,
} from "./session.ts";
import { getAuthEpoch } from "./tokenStore.ts";

export type SessionStatus = "bootstrapping" | "signed-in" | "signed-out";

interface SessionContextValue {
  status: SessionStatus;
  /** How the last session ended, as far as this page knows; `null` if none
   * has. */
  endedBy: "expired" | "logout" | null;
  /** Adopt the access token from a fresh /api/auth/login and mark signed-in. */
  signIn: (accessToken: string) => void;
  logout: () => Promise<void>;
}

const SessionContext = createContext<SessionContextValue | null>(null);

export function SessionProvider({
  children,
  newEntry = false,
}: {
  children: ReactNode;
  /** Whether the page started on a history entry opened since the tab's last
   * logout: a link opened afresh, and not a page of the last session. */
  newEntry?: boolean;
}) {
  const [status, setStatus] = useState<SessionStatus>("bootstrapping");
  const navigate = useNavigate();
  const queryClient = useQueryClient();

  // The latest router location, kept in a ref so the hard-logout handler can
  // read where the user was without re-binding the handler on every navigation.
  // A failed refresh runs the handler outside React's render, so it needs the
  // current location at call time, not at bind time.
  const location = useLocation();
  const locationRef = useRef(location);
  locationRef.current = location;
  // A link opened afresh is the visitor's own, so a logout before it does not
  // count.
  const [endedBy, setEndedBy] = useState<SessionContextValue["endedBy"]>(() =>
    !newEntry && isTabLoggedOut() ? "logout" : null,
  );

  // Reset to signed-out and send the user to /login. Used both for an explicit
  // logout and for a hard logout triggered by a failed transparent refresh.
  // Drop every cached query so the previous user's data (user, communities,
  // servers, members…) can never render for the next account on a shared
  // browser. Its toasts, upload and requests in flight end in the session core
  // (`sessionEnd.ts`), so none of them writes here later. Per-device prefs
  // (language, module-level UI stores) live outside the query cache and are
  // intentionally left untouched.
  //
  // An involuntary expiry (reason "expired") captures where the user was so
  // login can return them there and explain the logout; a deliberate logout (no
  // reason) lands on a clean /login.
  const resetToSignedOut = useCallback(
    (reason?: LogoutReason) => {
      queryClient.clear();
      setStatus("signed-out");
      setEndedBy(reason ?? "logout");
      setTabLoggedOut(reason === undefined);
      navigate(
        reason === "expired" ? expiredLoginPath(locationRef.current) : "/login",
      );
    },
    [navigate, queryClient],
  );

  // Wire the framework-free session core to React: the client retries 401s
  // through the single-flight refresh, and a hard logout resets this state.
  useEffect(() => {
    setRefresher(refreshForRetry);
    setHardLogoutHandler(resetToSignedOut);
  }, [resetToSignedOut]);

  // Bootstrap once on load: the cookie is exchanged for an access token via the
  // NON-rotating /api/auth/session probe, so a page load / F5 never rotates the
  // refresh token and can never leave a torn rotation in the jar. Rotation
  // stays on the in-session refresh path. The probe decides signed-in vs
  // signed-out — unless a sign-in or logout overtook it, in which case that
  // already set the status and the probe's result is stale. The epoch is
  // re-checked here, where the status is applied, because the session can
  // change after the result was computed but before this runs. An unexpected
  // rejection is a failed restore like any other: it resolves signed-out rather
  // than leaving the provider bootstrapping forever.
  useEffect(() => {
    let active = true;
    const epoch = getAuthEpoch();
    restoreSession()
      .catch(() => "signed-out" as const)
      .then((result) => {
        if (active && result !== "superseded" && epoch === getAuthEpoch()) {
          setStatus(result);
          if (result === "signed-in") setTabLoggedOut(false);
        }
      });
    return () => {
      active = false;
    };
  }, []);

  // The caller holds the access token /api/auth/login issued; adopt it and flip
  // to signed-in. The refresh cookie is set by that same response, so a later
  // reload re-bootstraps cleanly. Adopting it through the session core starts a
  // new authentication epoch, so nothing still in flight from an earlier
  // session can replace it.
  const signIn = useCallback((accessToken: string) => {
    signInSession(accessToken);
    setStatus("signed-in");
    setEndedBy(null);
    setTabLoggedOut(false);
  }, []);

  const logout = useCallback(async () => {
    await logoutSession();
  }, []);

  const value = useMemo<SessionContextValue>(
    () => ({ status, endedBy, signIn, logout }),
    [status, endedBy, signIn, logout],
  );

  return (
    <SessionContext.Provider value={value}>{children}</SessionContext.Provider>
  );
}

export function useSession(): SessionContextValue {
  const value = useContext(SessionContext);
  if (value === null) {
    throw new Error("useSession must be used within a SessionProvider");
  }
  return value;
}
