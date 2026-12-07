import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { BoardPage } from "./BoardPage";
import { BoardErrorBoundary } from "./components/BoardErrorBoundary";
import "./styles/board.css";
import "./styles/board-theme.css";
import "./styles/dashboard.css";

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      retry: 1,
      // Focus refetch is intentionally left at the TanStack default (true): the
      // board only polls, so this catches up immediately when a backgrounded tab
      // becomes visible again.
      staleTime: 2_000,
    },
    mutations: { retry: 0 },
  },
});

const container = document.getElementById("board-root");
if (container) {
  createRoot(container).render(
    <StrictMode>
      <QueryClientProvider client={queryClient}>
        <BoardErrorBoundary>
          <BoardPage />
        </BoardErrorBoundary>
      </QueryClientProvider>
    </StrictMode>,
  );
}
