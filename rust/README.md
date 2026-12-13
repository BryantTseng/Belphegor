# belphegord — Phase 1a read-only board API (Rust skeleton)

Read-only preview of the Belphegor board API. **Python is still the default backend**: nothing in
`bridge.py`, `install.sh`, the systemd unit, or the frontend calls this binary.

## Works now
- `GET /health` → `{ok, board, agent, version}` (`server.py:503-507`).
- `GET /api/kanban/boards` → `{boards: [{id, name, url, columns, card_count}]}` (`sqlite.py:880-915`).
- `GET /api/kanban/board?board_id=` → `{id, name, columns, labels, cards, trigger_label, build_id}` (`server.py:598-612`).
- `GET /api/kanban/card?card_id=` → `{card, runs, workspace}` (`server.py:613-623`, `sqlite.py:2084-2201`).
- Errors match Python: missing id → `400 {"error": "… is required"}`, unknown board/card → `400`, missing DB → `500` JSON.
- JSON bytes match `json.dumps` (default separators, `ensure_ascii=True`).

## Run
```bash
cargo run -p belphegord -- --port 8788   # bind defaults to 127.0.0.1
cargo test                               # 9 unit + 9 HTTP contract tests
```
Point at a board with `BELPHEGOR_BOARD_DB` or `[paths] board_db` in `$BELPHEGOR_CONFIG_FILE` (TOML wins over env, `config.py:237-242`); `[runtime] bind`/`port` set the flag defaults.

## Not implemented
Writes, runner/jobs/liveness, SSE, reports, audit, approvals, workspace/git inspection, console
pages, static files. `/health.version` is the bare `VERSION` file (no `+build.<n>.<sha>`); card
`body_html` is a Markdown subset (`report/markdown.py` differs for tables, images, SVG fences).
The DB opens `SQLITE_OPEN_READ_ONLY`; reading WAL creates empty `-wal`/`-shm` sidecars only.
