"use strict";

/* Native kanban board: hands the mount point to the prebuilt React bundle.
 * Dynamic import keeps the classic deferred <script> tag working; the bundle
 * is an ES module that resolves its chunks relative to /static/kanban/. */
import("/static/kanban/app.js").catch((err) => {
  const root = document.getElementById("board-root");
  if (root) {
    root.textContent = "Could not load the board bundle. Run `cd frontend && npm run build`.";
  }
  console.error("kanban bundle failed to load", err);
});
