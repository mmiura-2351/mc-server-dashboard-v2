import type { ReactNode } from "react";
import type { RouteObject } from "react-router";

/**
 * The route list of a data router that leaves every URL to `element`, whose own
 * routes read it.
 *
 * `*` does not match a path that decodes to a line terminator (see
 * `RoutesOrNotFound` in App.tsx). The router then renders `errorElement`, so
 * that is `element` too, which shows its not-found page.
 */
export function rootRoutes(element: ReactNode): RouteObject[] {
  return [{ path: "*", element, errorElement: element }];
}
