# Parity harness (Phase 0)
Freezes the read-only Python board API as JSON so `belphegord` can be measured
against it: `GET /health`, `/api/kanban/boards`, `/api/kanban/board?board_id=…`
and `/api/kanban/card?card_id=…` — status, `Content-Type`, normalized JSON body.
The fixture is one board, two lists, three cards (label, two comments, checklist,
attachment) built through the real SQLite provider with fixed ids/timestamps;
ids stay unmasked on purpose.
Capture (rewrites `tools/parity/goldens/`):
`python3 tools/parity/capture_goldens.py`
Replay: `python3 tools/parity/check_parity.py --base-url http://127.0.0.1:8787`
(or `BELPHEGOR_PARITY_URL`). Each golden prints `OK <file>` or `DIFF <file>` and
any diff exits 1. For a server without the fixture board, run
`capture_goldens.py --seed DIR`, start it with `BELPHEGOR_BOARD_DB=DIR/board.sqlite3`,
then replay; the same command later points at `belphegord` unchanged.
Only `check_parity.normalize` masks: ISO-8601 timestamps, `+build.*` version
metadata, temp absolute paths, and non-empty `build_id`/`run_id`/`session_id`;
ids, names, counts and positions compare as-is.
Limits: capture drives the handler in-process (no sockets); only GET read paths
are frozen — no SSE, writes, HTML/attachment pages, or headers beyond
`Content-Type`.
