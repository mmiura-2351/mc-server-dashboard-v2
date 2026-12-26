/**
 * Shared render helper mirroring the ambient provider stack from `main.tsx`,
 * for tests that mount the real `<App/>` under its providers.
 *
 * Test-friendly differences from `main.tsx`: a fresh `QueryClient` per call
 * with retries off (so error cases fail fast and state never leaks between
 * cases), and a memory router in place of the browser one so a test can drive
 * the route via `path`. Network mocks stay file-local.
 */

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "@testing-library/react";
import type { ReactNode } from "react";
import type { InitialEntry } from "react-router";
import { App } from "../App.tsx";
import { SessionProvider } from "../auth/SessionProvider.tsx";
import { ActiveCommunityProvider } from "../permissions/ActiveCommunityProvider.tsx";
import { MemoryDataRouter } from "./routers.tsx";

function testQueryClient(): QueryClient {
  return new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });
}

interface RenderAppOptions {
  /** Initial router entry; the memory router's `initialEntries[0]`. */
  path?: string;
  /** The history to start from, in place of `path`. */
  history?: InitialEntry[];
  /** Whether the page starts on an entry opened since the tab's last logout. */
  newEntry?: boolean;
  /** The entry of `history` to start at; the last by default. */
  index?: number;
  /**
   * Extra nodes rendered as siblings of `<App/>` inside the provider stack,
   * e.g. a probe that reads router/session context for assertions.
   */
  extras?: ReactNode;
}

/** Render `<App/>` under the same provider stack as `main.tsx`. */
export function renderApp({
  path = "/",
  history = [path],
  index,
  newEntry,
  extras,
}: RenderAppOptions = {}) {
  const queryClient = testQueryClient();
  const result = render(
    <QueryClientProvider client={queryClient}>
      <MemoryDataRouter initialEntries={history} initialIndex={index}>
        <SessionProvider newEntry={newEntry}>
          <ActiveCommunityProvider>
            {extras}
            <App />
          </ActiveCommunityProvider>
        </SessionProvider>
      </MemoryDataRouter>
    </QueryClientProvider>,
  );
  return { ...result, queryClient };
}
