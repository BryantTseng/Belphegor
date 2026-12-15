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
    // Preserve line breaks in CSS so separate edits merge cleanly in Git.
    cssMinify: false,
    rollupOptions: {
      // Named input so the extracted stylesheet is assets/app.css (Vite names
      // CSS after the entry chunk, which would otherwise be "index").
      input: { app: "index.html" },
      output: {
        entryFileNames: "app.js",
        chunkFileNames: "chunks/[name]-[hash].js",
        assetFileNames: "assets/[name][extname]",
      },
    },
  },
  server: {
    // Dev-only convenience: `npm run dev` proxies the contract endpoints to a
    // locally running Belphegor (http://127.0.0.1:8787).
    proxy: {
      "/api": "http://127.0.0.1:8787",
      "/static": "http://127.0.0.1:8787",
    },
  },
});
