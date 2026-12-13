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
Frozen beyond the body: the handler's key order (`body_key_order`) and the
header subset `Content-Type`, `Cache-Control`, `X-Content-Type-Options`,
`Content-Disposition`, `Content-Security-Policy` — only where the route sets it.
Limits: capture drives the handler in-process (no sockets); only these four GET
read paths are frozen, and `run`/`workspace`/liveness fields are still
placeholders in the fixture (next iteration). The rest of the Phase 0 corpus
(remaining handlers, HTML pages, SSE, signed links, HMAC/journal) is not covered
yet.

## Replay against the Rust binary
One command builds `belphegord`, seeds the fixture in a temp dir, starts it on a
free loopback port with `BELPHEGOR_BOARD_DB` pointing at that fixture and
`BELPHEGOR_CONFIG_FILE` at a missing file plus a scrubbed `HOME` (so the host
config never leaks in), waits for `/health`, and replays the goldens:
`python3 tools/parity/check_rust.py`
It prints `OK <golden>` per match, a `parity: N/4 goldens OK (url)` line, and
exits with the checker's code. `--no-build` reuses an existing
`rust/target/debug/belphegord`, `--goldens DIR` replays another corpus, and
`--verbose` streams the server output. Both `cargo` and the fixture must be
local: the script builds and seeds them itself, nothing is downloaded.
The matching test is gated so the normal suite needs neither cargo nor Rust:
`BELPHEGOR_RUST_PARITY=1 python3 -m unittest discover -s tests -p 'test_parity_harness.py' -v`
