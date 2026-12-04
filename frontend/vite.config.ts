import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// Build output is committed under console/static/kanban and served by the
// stdlib console at /static/kanban/... The console page links
// /static/kanban/assets/app.css and dynamically imports /static/kanban/app.js.
export default defineConfig({
  base: "/static/kanban/",
  plugins: [react()],
  build: {
    outDir: "../console/static/kanban",
    emptyOutDir: true,
    manifest: "manifest.json",
    sourcemap: false,
    rollupOptions: {
      output: {
        entryFileNames: "app.js",
        chunkFileNames: "chunks/[name]-[hash].js",
        assetFileNames: "assets/[name][extname]",
      },
    },
  },
  server: {
    // Dev-only convenience: `npm run dev` proxies the contract endpoints to a
    // locally running kb-agent (http://127.0.0.1:8787).
    proxy: {
      "/api": "http://127.0.0.1:8787",
    },
  },
});
