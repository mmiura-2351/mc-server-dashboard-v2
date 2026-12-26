import { QueryClientProvider } from "@tanstack/react-query";
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { createBrowserRouter } from "react-router";
import { RouterProvider } from "react-router/dom";
import { App } from "./App.tsx";
import { isEntryOpenedSinceLogout } from "./auth/loggedOutTab.ts";
import { SessionProvider } from "./auth/SessionProvider.tsx";
import { initLanguage } from "./i18n/index.ts";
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

const newEntry = isEntryOpenedSinceLogout();

// A data router, for `useBlocker`: the Files tab holds a navigation that would
// drop an unsaved draft. `App` declares the routes itself.
const router = createBrowserRouter(
  rootRoutes(
    <SessionProvider newEntry={newEntry}>
      <ActiveCommunityProvider>
        <App />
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
