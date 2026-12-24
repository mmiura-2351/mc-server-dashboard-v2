/**
 * Drop-in stand-ins for `MemoryRouter` and `BrowserRouter` built on a data
 * router, as `main.tsx` uses: `useBlocker`, which the Files tab calls, throws
 * under the plain ones.
 */

import { type ReactNode, useEffect, useState } from "react";
import {
  createBrowserRouter,
  createMemoryRouter,
  type InitialEntry,
} from "react-router";
import { RouterProvider } from "react-router/dom";
import { rootRoutes } from "../rootRoutes.ts";

export function MemoryDataRouter({
  initialEntries,
  initialIndex,
  children,
}: {
  initialEntries: InitialEntry[];
  initialIndex?: number;
  children: ReactNode;
}) {
  const [router] = useState(() =>
    createMemoryRouter(rootRoutes(children), {
      initialEntries,
      initialIndex,
    }),
  );
  return <RouterProvider router={router} />;
}

export function BrowserDataRouter({ children }: { children: ReactNode }) {
  const [router] = useState(() => createBrowserRouter(rootRoutes(children)));
  // Stop listening to the window's history once the test unmounts.
  useEffect(() => () => router.dispose(), [router]);
  return <RouterProvider router={router} />;
}
