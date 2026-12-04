import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { BoardPage } from "./BoardPage";
import "./styles/board.css";

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      retry: 1,
      refetchOnWindowFocus: false,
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
        <BoardPage />
      </QueryClientProvider>
    </StrictMode>,
  );
}
