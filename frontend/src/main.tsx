import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { lazy, StrictMode, Suspense } from "react";
import { createRoot } from "react-dom/client";
import App from "./App";
import { ErrorBoundary } from "./components/ErrorBoundary";
import "@fontsource-variable/sofia-sans-semi-condensed";
import "./i18n";
import "@fontsource-variable/inter";
import "./index.css";
import "./designs/classic.css";
import "./designs/slop2gether.css";
import "./lib/theme";

/** A shared dashboard (#217): read-only, without signing in. */
const PublicDashboard = lazy(() => import("./features/dashboards/PublicDashboard"));
const shared = window.location.pathname.match(/^\/d\/([\w-]+)\/?$/)?.[1];

const queryClient = new QueryClient({
  defaultOptions: { queries: { refetchOnWindowFocus: false, retry: 1, staleTime: 5_000 } },
});

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <QueryClientProvider client={queryClient}>
      <ErrorBoundary>
        {shared ? (
          <Suspense fallback={null}>
            <PublicDashboard token={shared} />
          </Suspense>
        ) : (
          <App />
        )}
      </ErrorBoundary>
    </QueryClientProvider>
  </StrictMode>,
);

if (import.meta.env.PROD && "serviceWorker" in navigator) {
  void navigator.serviceWorker.register("/sw.js");
}
