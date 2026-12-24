import { QueryClientProvider } from "@tanstack/react-query";
import { StrictMode, useSyncExternalStore } from "react";
import { createRoot } from "react-dom/client";
import { createBrowserRouter } from "react-router";
import { RouterProvider } from "react-router/dom";
import { App } from "./App.tsx";
import { SessionProvider } from "./auth/SessionProvider.tsx";
import { getLanguage, initLanguage, subscribeLanguage } from "./i18n/index.ts";
import { ActiveCommunityProvider } from "./permissions/ActiveCommunityProvider.tsx";
import { createQueryClient } from "./queryClient.ts";
import { rootRoutes } from "./rootRoutes.ts";
import "./styles/global.css";
import "./styles/shell.css";

initLanguage();

const queryClient = createQueryClient();

const rootElement = document.getElementById("root");
if (rootElement === null) {
  throw new Error("Root element #root not found");
}

// Re-render the app subtree when the language switches: `t()` reads a
// module-level dictionary, so a `key` keyed on the active language remounts the
// `App` subtree and every `t()` call re-evaluates — without a full page reload,
// which would tear down an in-flight session-refresh rotation and could sign
// the user out. The session/query providers sit above the key boundary so the
// switch does not re-bootstrap the session or drop cached queries; they carry
// no `t()` of their own.
function LanguageRoot() {
  const language = useSyncExternalStore(subscribeLanguage, getLanguage);
  return <App key={language} />;
}

// Read before the router starts, which writes its own state to the entry.
const newEntry = window.history.state === null;

// A data router, for `useBlocker`: the Files tab holds a navigation that would
// drop an unsaved draft. `App` declares the routes itself.
const router = createBrowserRouter(
  rootRoutes(
    <SessionProvider newEntry={newEntry}>
      <ActiveCommunityProvider>
        <LanguageRoot />
      </ActiveCommunityProvider>
    </SessionProvider>,
  ),
);

createRoot(rootElement).render(
  <StrictMode>
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>
  </StrictMode>,
);
