import { MutationCache, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { BrowserRouter } from "react-router-dom";
import { ApiError } from "./api";
import App from "./App";
import { refreshShown } from "./events";
import { LangProvider } from "./i18n";
import "./styles.css";

// If a deploy replaced hashed JS chunks while this tab was open, reload once when a
// lazy-loaded chunk fails to fetch instead of breaking navigation.
const PRELOAD_RELOAD_KEY = "am.preload_reload_at";
window.addEventListener("vite:preloadError", (event) => {
  event.preventDefault();
  try {
    const last = Number(window.sessionStorage.getItem(PRELOAD_RELOAD_KEY) || "0");
    if (Date.now() - last < 15_000) return;
    window.sessionStorage.setItem(PRELOAD_RELOAD_KEY, String(Date.now()));
  } catch {
    // ignore storage errors
  }
  window.location.reload();
});

const client: QueryClient = new QueryClient({
  // Whatever a person did shows everywhere it appears on screen, not only in the
  // queries the button names; work that finishes later arrives as a live event.
  mutationCache: new MutationCache({ onSuccess: () => refreshShown(client) }),
  defaultOptions: {
    queries: {
      staleTime: 15_000,
      refetchOnWindowFocus: true,
      // A 4xx will not change on retry, and 503 means the host is not set up yet.
      retry: (count, error) => !(error instanceof ApiError && (error.status < 500 || error.status === 503)) && count < 2,
    },
  },
});

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <QueryClientProvider client={client}>
      <LangProvider>
        <BrowserRouter>
          <App />
        </BrowserRouter>
      </LangProvider>
    </QueryClientProvider>
  </StrictMode>,
);
