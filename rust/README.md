# belphegord — Phase 1a read-only board API (Rust skeleton)

Read-only preview of the Belphegor board API. **Python is still the default backend**: nothing in
`bridge.py`, `install.sh`, the systemd unit, or the frontend calls this binary.

## Works now
- `GET /health` → `{ok, board, agent, version}` (`server.py:503-507`).
- `GET /api/kanban/boards` → `{boards: [{id, name, url, columns, card_count}]}` (`sqlite.py:880-915`).
- `GET /api/kanban/board?board_id=` → `{id, name, columns, labels, cards, trigger_label, build_id}` (`server.py:598-612`); `board()` appends `trigger_label` after `cards` (`kanban.py:181-183`).
- `GET /api/kanban/card?card_id=` → `{card, runs, workspace}` (`server.py:613-623`, `sqlite.py:2084-2201`).
- Errors match Python: missing id → `400 {"error": "… is required"}`, unknown board/card → `400`, missing DB → `500` JSON.
- JSON bytes match `json.dumps` (default separators, `ensure_ascii=True`), key order included; `rust/tests/http.rs` asserts the ordered key set of every response and of each snapshot card.

## Run
```bash
cargo run -p belphegord -- --port 8788   # bind defaults to 127.0.0.1
cargo test                               # 15 unit + 9 HTTP contract tests (24)
```
Point at a board with `BELPHEGOR_BOARD_DB` or `[paths] board_db` in `$BELPHEGOR_CONFIG_FILE` (TOML wins over env, `config.py:237-242`); `[runtime] bind`/`port` set the flag defaults.

## Version metadata
`build.rs` bakes `VERSION` plus git metadata (`<base>+build.<commit-count>.<short-sha>[.dirty]`,
matching `version.py`) into the binary, so serving a request never spawns git. **Rebuild after every
commit** to refresh it: `cargo build` reruns whenever `VERSION`, the resolved git ref/`HEAD`, or the
git index changes. Set `BELPHEGOR_VERSION_BUILD=off` (or `0`/`false`/`no`) at build time to bake the
bare base; set it at runtime to serve the bare base even from a metadata-bearing binary.

## Not implemented
Writes, runner/jobs/liveness, SSE, reports, audit, approvals, workspace/git inspection, console
pages, static files. Card `body_html` is a Markdown subset (`report/markdown.py` differs for
tables, images, SVG fences).
The DB opens `SQLITE_OPEN_READ_ONLY`.

## Known divergence (parity gaps to close before shadow mode)
- **`active` on snapshot cards:** Python stamps live run state (`run`/`plan`/`audit`/`queued`) in
  `kanban._apply_active` (`kanban.py:134-160`). The key and its position (after `blocks`) are
  present but always `null` here; the same goes for `card.active` and `last_run_status`.
- **HTTP methods:** Python's request loop has no per-route method check, so a `POST` to a GET-only
  path falls through to the webhook catch-all and answers `401` with an empty body
  (`server.py:1314-1322`). axum returns `405 Method Not Allowed` instead. Deferred: reproducing the
  catch-all is not worth it while the frontend only issues GETs.
- **Float formatting:** Rust's `serde_json` writes `1e16`, `json.dumps` writes `1e+16`, so a
  large/exponential `position` differs byte-wise.
- **Per-request connection:** every request opens a read-only connection, which creates `-wal`/`-shm`
  sidecars next to the DB. It fails on an unwritable board directory, and a WAL that needs recovery
  requires a writer (Python's provider holds one). Fix before shadow mode.
