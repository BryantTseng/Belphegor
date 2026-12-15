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
(remaining handlers, SSE, signed links, HMAC/journal) is not covered yet; the
console HTML pages are frozen by the route gates below.

## Route gates (non-JSON routes)
`tools/parity/route_gates.py` freezes what the board API goldens skip: redirects,
static assets, root icon aliases, misses, method gates, and all seven console
HTML pages (`GET /kanban`, `/boards`, `/tools`, `/tasks`, `/settings`, `/logs`,
`/prompts`).
Capture drives the real Python handler in-process (no socket, board, or config)
and writes `tools/parity/route_goldens.json`; bodies up to 4096 bytes are frozen
as exact UTF-8 text, larger ones as a sha256.
HTML pages get a 32768-byte text budget so every page is frozen as text (a Rust
typo then shows as a unified diff, not a hash mismatch), and the version pill is
the one value masked, on **both** capture and check: the `<span
id="version-pill" …>` value carries the git build stamp, so
`v1.0.0+build.572.fbb72fc` is stored and compared as `v<version>`. The regex is
anchored on `id="version-pill"`, so any other version-looking text in a page
stays byte-exact.
`python3 tools/parity/route_gates.py --capture` (the default) rewrites it;
`python3 tools/parity/route_gates.py --base-url http://127.0.0.1:8788` replays it
against any server (the Rust port), printing `OK <method> <path>` or
`DIFF <method> <path>` plus a header/status line or a unified text-body diff and
exiting 1 on any diff. Redirects are never followed, and `..` segments are sent
verbatim (no urljoin), because both are part of the contract.
The `/settings` page is the one page whose Rust body is not embedded in
`console.rs`: it comes from `rust/assets/settings.html`, the exact `<main>` slice
of `console.render("settings")` with no trailing newline. Regenerate that asset
from the repo root **before** `--capture`:
`python3 -c "import console; p=console.render('settings'); print(p.split('<main>\n',1)[1].rsplit('\n  </main>',1)[0], end='')" > rust/assets/settings.html`.
The ordering matters: capture freezes Python only, so refreshing the asset after
a capture leaves the golden and the Rust body out of step with no diff to show
it — and `tests/test_parity_harness.py` compares the asset byte for byte with the
live slice, failing on a stale one.
Frozen: `GET /`, `/ui`, `/board`, `/board/deep` → 302 `Location: /kanban`, no
content type, empty body; `/static/console.css`, `/static/pages/kanban.js`,
`/static/kanban/app.js` and `/favicon.svg` → 200 with `Cache-Control: no-cache`;
the seven console pages → 200 `text/html; charset=utf-8`, exact body with only
the version pill masked; `/static/nope.css`, `/static/../Cargo.toml`,
`/static/%2e%2e/Cargo.toml` → 404 `text/plain; charset=utf-8` `not found`;
`HEAD /`, `PUT`/`DELETE` on a static path → bare 404 with no headers;
`GET /api/does-not-exist` → bare 404 (Python sets no JSON error body for an
unknown API path).
The corpus sits beside `goldens/` on purpose: `check_parity.py` and `shadow.py`
read every `goldens/*.json` as one board golden, so a list-shaped file there
would break them.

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

## Status parity
`tools/parity/status_parity.py` proves `GET /api/status` answers alike on both
backends with no goldens: each scenario seeds one temp tree (config.toml, env
paths, `repos/` with `.git` repos, a dot dir that must be ignored, plain dirs,
extra repos via `BELPHEGOR_REPOS`, and a pricing cache under `state/`), starts
the real Python handler in-process (patching `runtime` config/repos/label/job
globals and the pricing memory cache) and `belphegord` with the same env, and
sends `GET /api/status` to both. Four scenarios cover TOML-over-env config,
env-only settings with the default `~/.config/belphegor/env` path, TOML model
overrides with a stale cache, and a corrupt cache with TTL 0.
`python3 tools/parity/status_parity.py` (or `--no-build` to reuse
`rust/target/debug/belphegord`; `--verbose` streams the server output) prints
`OK <scenario>`/`DIFF <scenario>` and ends
`status parity: 4/4 scenarios OK`; exit 0 clean, 1 any diff, 2 setup failure
(no cargo, no binary, server not ready). Only `uptime_sec`,
`pricing.cache_age_sec`, `pricing.cache_fetched_at` and `+build.*` metadata
inside `version` are masked; `config_path`, `env_path` and every other value
compare exactly, alongside status, the frozen header subset, ordered keys and
the parsed JSON body. `--python-only` starts no Rust side, pins each scenario's
Python status/body shape and checks the mask leaves paths exact
(`status parity: 5/5 checks OK (python-only)`).

## Shadow diff monitor
### In-server shadow mode
Setting `BELPHEGOR_BACKEND=rust` on the Python server keeps Python as the sole
responder: for JSON `GET` read routes (`/health` and `/api/*` except
`/api/kanban/transcript/stream` and `/api/kanban/attachment`) it sends the same
request to `BELPHEGOR_SHADOW_URL` (default `http://127.0.0.1:8788`) in a daemon
thread and logs only non-empty diffs (`DIFF <path>` at warning; connection
failures log `ERROR shadow <path>: …`). Any other or unset value disables shadow
work; responses and timing are never changed. The standalone monitor below does
the same over the golden request list against two live servers.
Phase 1 shadow mode sends the same request to both backends and only logs the
difference; Python still serves every answer. `tools/parity/shadow.py` does that
against live servers:
`python3 tools/parity/shadow.py --base-url http://127.0.0.1:8787 --shadow-url http://127.0.0.1:8788 --once`
It takes only the `request` (method + path) from each golden, fetches both
sides, and reuses `check_parity.normalize`, `compare`, `compare_key_order` and
the frozen header subset — the golden status/body are not compared, because a
live board legitimately differs from the fixture. Live runs must point **both**
servers at the same seeded DB (`BELPHEGOR_BOARD_DB=DIR/board.sqlite3`); otherwise
fixture ids miss on both sides and the only honest evidence is a 2xx comparison.
In a diff, Python is the left (`golden`) side and the shadow is the right
(`target`) side. Per endpoint it logs `OK <path>`, `DIFF <path>`, or
`VACUOUS <path>` with both statuses — a non-2xx pair is never parity evidence
(both sides can agree on `400`), so it never counts as OK — and errors as
`ERROR <side> <path>: <reason>` (connection failures never raise). Body dumps in
a diff are capped at 2000 characters with a `…truncated` marker; the compact
key-path lines above them are kept. Each cycle ends with a UTC timestamp and the
`OK`/`DIFF`/`ERROR`/`VACUOUS` counts. `--log FILE` appends the log there instead
of stdout; nothing else is written and no host config is read.
Only `GET` goldens are accepted (any other method exits 1 before a request is
sent), and an unreadable golden exits 1 with `ERROR goldens <file>: <reason>`.
Repeats every 30 s (`--interval`, must be > 0) until SIGINT (exit 0); `--once`
is for CI: exit 0 all match, 1 any diff, vacuous endpoint, or request error, and
2 only when the base side answered at least once while every shadow request
failed to connect (base never answering is an ordinary exit 1). `--goldens DIR`
swaps the corpus; `--timeout SECONDS` bounds each request and must be > 0.

## Write parity
`tools/parity/write_parity.py` proves write endpoints behave identically on
both backends: HTTP answer **and** stored rows.
`python3 tools/parity/write_parity.py` (or `--no-build` to reuse
`rust/target/debug/belphegord`; `--verbose` streams the server's output).
It seeds the fixture from `capture_goldens.build_fixture`, closes it, and clones
the SQLite file twice with SQLite's backup API — `python/board.sqlite3` and
`rust/board.sqlite3` — never a raw file copy of a live DB. Each clone then gets
one extra card inserted directly (`write_parity.seed_footer_card`, never through
`build_fixture`: the read goldens freeze the fixture's three-card shape) whose
description ends with `<!-- opencode-session:ses_fixture123 -->`, so the edit
group can prove the session footer survives a real edit on both backends. Each
clone also gets a second board with one list and one card
(`write_parity.seed_foreign_card`), so the link group has a real foreign card to
refuse.
The real Python handler runs in-process over the Python copy (same runtime
globals as `capture_goldens`), and `belphegord` starts over the Rust copy on a
free port with the `check_rust.server_env` whitelist (`PATH`, scrubbed `HOME`,
`BELPHEGOR_BOARD_DB`, missing `BELPHEGOR_CONFIG_FILE`) plus the upload group's
`BELPHEGOR_MAX_ATTACHMENT_MB=1`.
One runner serves every endpoint group: each case is sent identically to both
with `Content-Type: application/json` (the upload group sends its own type), the
status and normalized JSON body are diffed (reusing
`check_parity.normalize`/`compare`), and the rows that group stores are diffed
after **every** case. The Python status must also match the
tables below — agreeing on a wrong status is not parity. The seven groups run in
a fixed order — comments, moves, creates, edits, labels, links, uploads —
because each one builds on the rows the previous group left behind.

### Comments (`POST /api/kanban/comments`)

| case | body | Python status |
|------|------|---------------|
| `valid_comment` | `{"card_id": <fixture card>, "text": "hello"}` | 200 |
| `missing_text` | `{"card_id": <fixture card>}` | 400 |
| `unknown_card` | `{"card_id": "1700000000000000999", "text": "hello"}` | 400 |
| `malformed_json` | `{not json` | 400 |
| `cross_origin` | the valid comment with `Origin: http://evil.example` | 403 |
| `chunked_body` | the valid comment, chunked over a raw socket, no `Content-Length` | 400 |

After the group it prints `comments_rows`: the whole-table comment count and the
card's `comments` rows (`seq`, `card_id`, bodies, author kind/username compared
exactly; `id` masked as `<id>`, timestamps as `<timestamp>`) from both DBs. The
last two cases are no-write probes: the cross-origin one must answer 403 and add
zero rows to either table, and the chunked one must answer 400
`card_id and text are required` and add zero rows. Python reads only its declared
`Content-Length` (`server.py:419`), so an undeclared chunked body is an empty
body (`{}`) there; the Rust route must reject it the same way instead of reading
the stream.

### Moves (`POST /api/kanban/move`)

| case | body | Python status |
|------|------|---------------|
| `valid_move` | `{"card_id": <fixture card>, "list_id": <Doing list>, "position": 1.5}` | 200 |
| `default_position_move` | `{"card_id": <second card>, "list_id": <Doing list>}` (no `position`) | 200 |
| `negative_position` | `position: -1` | 400 |
| `non_numeric_position` | `position: "abc"` | 400 |
| `move_unknown_card` | `{"card_id": "1700000000000000999", "list_id": <Doing list>, "position": 1.0}` | 200 |
| `move_cross_origin` | a valid move with `Origin: http://evil.example` | 403 |

After every case it diffs the whole `cards` table — count and every row, ordered
by id — with `id`, `board_id`, `list_id`, `title`, `description`, `position` and
`created_at` compared exactly and only `updated_at` masked as `<timestamp>`; a
move that renames a card or adds/drops a row is a DIFF, not just a wrong answer.
A move without `position` must land on the provider default `65536`. The last
case is a no-write probe (its `position: 7.0` must never reach the table), and
the unknown card must reproduce Python's contract: `200 {"ok": true, "result":
false}` — a card or list that does not resolve is **not** a 4xx on this route.
The group ends with `cards_rows`, the same table comparison printed once.
The two bad positions answer 400 `position must be a finite non-negative
number`, and `bool`/numeric strings are rejected like any other non-number.

### Creates (`POST /api/kanban/cards`)

| case | body | Python status |
|------|------|---------------|
| `valid_create` | `{"board_id": <fixture board>, "list_id": <To-Do list>, "title": "Labeled card", "description": "hello **parity**", "labels": [{"title": "bug", "color": "ff0000"}]}` | 200 |
| `minimal_create` | board and list plus `"title": "Minimal card"` only | 200 |
| `missing_title` | board, list and a description, no title | 400 |
| `labels_not_a_list` | `"labels": "bug"` | 400 |
| `unknown_list` | `{"list_id": "1700000000000000998", …}` | 400 |
| `unknown_label` | `"labels": ["1700000000000000997"]` | 200 |
| `create_cross_origin` | a valid create with `Origin: http://evil.example` | 403 |

Creates run **after** the moves, so they append to the To-Do list the moves
emptied: positions `65536`/`65537`/`65538`, which both backends must reproduce.
Python reads `labels` entries as *titles*, so `unknown_label` (an id no label
has) creates a label with that title instead of rejecting; the three 4xx
answers are `board_id, list_id and title are required`, `labels must be a list`
and `list does not belong to the requested board`. The response body is compared
with only the generated `card.id`, `card.index` (the id's last four digits) and
`labels[].id` masked as `<id>`; title, description, `list_id`/`list_name`,
`position`, the label titles/colors, `body_html`, the counts and the empty
collections stay exact.

After every case it diffs two tables. `created_cards` is the whole `cards` table
ordered by list/position/title with `id`, `created_at` and `updated_at` masked,
so a missing, renamed, re-listed, re-positioned or extra card is a DIFF.
`card_labels` is every link ordered by card then label title with `card_id`,
`label_id` and `created_at` masked — the joined `card_title`/`label_title` name
each row, so a wrong card, a wrong label or a missing link is still a DIFF. The
group ends with `created_cards_rows` and `card_labels_rows`, and
`create_cross_origin` is the no-write probe: 403 with both tables identical
before and after.

### Edits (`POST /api/kanban/edit`)

| case | body | Python status |
|------|------|---------------|
| `edit_title` | `{"card_id": <third fixture card>, "title": "Edited title"}` | 200 |
| `edit_description` | `{"card_id": <third fixture card>, "description": "hello **edited**"}` | 200 |
| `edit_both` | title `"Both fields"` and description `"both **fields**"` | 200 |
| `edit_footer_preserved` | `{"card_id": <footer card>, "description": "new body"}` | 200 |
| `edit_no_fields` | `{"card_id": <third fixture card>}` | 400 |
| `edit_title_not_a_string` | `"title": 12` | 400 |
| `edit_description_too_long` | `"description": "<20001 x>"` | 400 |
| `edit_unknown_card` | `{"card_id": "1700000000000000999", "title": "Ghost"}` | 400 |
| `edit_cross_origin` | a valid edit with `Origin: http://evil.example` | 403 |

Edits run **last**, after the creates, on the third fixture card (in Doing at
position `65536`, untouched by the move group) and on the extra footer card
(also in Doing, position `80000`, seeded into both clones after the clone) — the
third card is the one the harness never moves, because a move into an action
column enqueues a run whose entry would then show up in the edit response's
`runs`. Every other row is already final, so only those two cards'
title/description may change. An omitted
field is absent from the body, never `null`: `edit_title` pins that the
description survives and `edit_description` that the title (now
`"Edited title"`) does.
The route coerces nothing, so `"title": 12` is a 400 `title must be a string`,
never `str(12)`. The length limit lives in the service
(`belphegor/kanban.py:569`, 20000 characters), so a 20001-character description
is a 400 `description is too long`. No title/description at all is a 400
`title or description is required`, and an unknown card is a 400
`card 1700000000000000999 not found` (the provider's `ValueError`, not a 404).

`edit_footer_preserved` is the cross-implementation footer proof: the seeded
card's stored description keeps `"new body\n\n<!-- opencode-session:ses_fixture123 -->"`,
its 200 response's `runs` still carries the `session`/`attached` entry (the
body is normalized, so the session id compares as `<id>`; the exact id is
asserted on the stored rows), and `footer_rows` compares the description in
both DBs byte for byte — a backend that drops or rewrites the footer is a
`DIFF footer_rows`, while the masked `edited_cards` diff already catches any
footer drift as a description change.

`updated_at` is masked everywhere else, so the edit group reads it raw: for the
first edit of a card (`edit_title`, `edit_footer_preserved`) `bumps` asserts the
stamp actually left the fixture value on **both** sides and that every other
card kept theirs. Consecutive edits inside one second legitimately share the
second-precision stamp, which is why only the first edit of each card is
checked.

After every case it diffs the whole `cards` table exactly like the create group
(`edited_cards`, ordered by list/position/title, `id`, `created_at` and
`updated_at` masked), and prints it as `edited_cards_rows`. The five rejections
are no-write probes: each must leave that table identical before and after.
The 200 body is the card-detail envelope `{ok, card, runs, workspace}` — the
same `card` the read goldens freeze, compared with only timestamps masked
(`<timestamp>`), so title, description, `body_html`, labels, checklists and
attachments stay exact; `runs` is `[]` and `workspace` is `null` in the fixture
and those shapes are frozen too, for the Rust port to match.

### Labels (`POST /api/kanban/labels`)

| case | body | Python status |
|------|------|---------------|
| `add_existing_label` | `{"card_id": <third fixture card>, "title": "bug"}` | 200 |
| `add_new_label` | `{"card_id": <third fixture card>, "title": "urgent", "color": "#00ff00"}` | 200 |
| `remove_label` | `{"card_id": <third fixture card>, "title": "bug", "action": "remove"}` | 200 |
| `edit_label_title_color` | `{"action": "edit", "label_id": <bug label>, "title": "defect", "color": "#112233"}` | 200 |
| `edit_missing_label_id` | `{"action": "delete"}` | 400 |
| `edit_no_fields` | `{"action": "edit", "label_id": <bug label>}` | 400 |
| `bad_action` | `{"card_id": <card>, "title": "x", "action": "frobnicate"}` | 400 |
| `bridge_managed_label` | `{"action": "edit", "label_id": <trigger label `ai`>, "title": "renamed"}` | 400 |
| `unknown_label_id` | `{"action": "delete", "label_id": "1700000000000000997"}` | 404 |
| `delete_label` | `{"action": "delete", "label_id": <bug label>}` | 200 |
| `label_cross_origin` | a valid add (`{"card_id": …, "title": "cross"}`) with `Origin: http://evil.example` | 403 |

Labels run **after** the edits, so every other row is final and this group adds
only board labels. It uses the third fixture card — the one no move enqueued —
so the add/remove answers keep `runs: []` and `workspace: null`. `bug` is the
fixture label the first card carries, named by title for add/remove and by id
(`1700000000000000009`) for edit/delete; the ids come from the fixture snapshot,
never a literal. `add_new_label` mints `urgent` per backend (position
`MAX(position)+65536`), so `add_new_label` and `remove_label` mask the label ids
in the response with `mask_label_ids`; every other answer keeps fixture ids
exact, `edit_label_title_color` echoing `label.id` and `delete_label` echoing
`{"ok": true, "deleted": <bug label id>}`.

The order inside the group is the contract: `bug` is attached, `urgent` is
auto-created, `bug` is detached, renamed/recolored, then deleted — delete comes
after the detach and also drops the links the first and `Labeled card` cards
still held. `edit_missing_label_id`/`bad_action`/`edit_no_fields`/
`bridge_managed_label` fail before any lookup, an unknown id is the provider's
`KeyError` (`404 label 1700000000000000997 not found`), and the trigger label
(`ai`, minted by `ensure_setup`) is refused with `bridge-managed labels cannot
be edited from the board` — in the fixture board that guard is the one
immutable label, so no extra label is seeded for it.

After every case it diffs three tables and prints them as `labels_rows`,
`card_labels_rows` and `label_cards_rows`. `labels` is every board label ordered
by title with `id`, `created_at` and `updated_at` masked while `board_id`,
`title`, `color` and `position` stay exact, so a wrong rename, color, position
or a deleted/extra row is a DIFF. `card_labels` is the create group's join
(`card_id`/`label_id`/`created_at` masked, both titles naming the row), so a
missing detach or an extra link is a DIFF. `label_cards` is the whole `cards`
table with the create-card mask — the created cards carry per-backend ids by
now, but titles/lists/positions/descriptions still compare exactly, which pins
that a label write never touches a card row (add/remove answer with the card).
The five rejections and the cross-origin probe are no-write cases: all three
tables must be identical before and after.

### Links (`POST /api/kanban/links`)

| case | body | Python status |
|------|------|---------------|
| `add_blocker` | `{"card_id": <third fixture card>, "blocker_id": <first fixture card>, "action": "add"}` | 200 |
| `remove_blocker` | the same pair with `"action": "remove"` | 200 |
| `self_link` | `{"card_id": <third card>, "blocker_id": <third card>, "action": "add"}` | 409 |
| `cross_board` | `blocker_id` = the seeded foreign card, `action: "add"` | 409 |
| `add_cycle_first` | the valid add again (A blocks B) | 200 |
| `cycle_rejected` | `{"card_id": <first card>, "blocker_id": <third card>, "action": "add"}` (B blocks A) | 409 |
| `link_unknown_card` | `card_id` = `1700000000000000999`, `action: "add"` | 404 |
| `missing_action` | card and blocker only, no `action` | 400 |
| `invalid_action` | `"action": "frobnicate"` | 400 |
| `link_cross_origin` | the valid add with `Origin: http://evil.example` | 403 |

Links run **last**, after the labels, on the third fixture card (the blocked
side, echoed back) and the first fixture card (the blocker), both final by then.
`card_id` is always the blocked card and `blocker_id` the blocker. The add
answers 200 with the refreshed card, so the body diff compares its `blocked_by`
(`[{id, title, list_name, done}]`) and `blocks` arrays exactly; the label group
left a per-backend `urgent` label on that card, so the three 200 answers reuse
`mask_label_ids`. Every id in the group is a fixture row, so the response ids
stay exact too.

The order inside the group is the contract: the add is removed again, then
re-added as the first half of the cycle (`cycle_rejected` adds the reverse edge
and must answer 409 `cycle` without storing it), so the group ends with exactly
one row. The refusals are Python's own shapes: a self link and a cross-board
pair are `409 self link` / `409 cross board`, an unknown card is the
service's `404 unknown card`, and a missing or unknown `action` is the route's
flat `400 invalid request` — the only link error that never names the problem.
The seeded foreign board/card is the sole card outside the fixture board, so
`cross_board` is a real 409 and not a second unknown-card case.

After every case it diffs the whole `card_links` table and prints it as
`card_links_rows`: count plus every `blocker_id`/`blocked_id`/`created_at` row
ordered by both endpoints, with only `created_at` masked as `<timestamp>` — both
card ids are exact, because a link never mints a card. A reversed edge, a
missing edge or an extra row is a DIFF, not just a wrong answer. The six
refusals and the cross-origin probe are the no-write cases: the table must be
identical before and after each one.

### Attachments (`POST /api/kanban/attachments`)

| case | request | Python status |
|------|---------|---------------|
| `upload_png` | `?card_id=<third fixture card>&name=shot.png`, body a 70-byte 1x1 PNG, `Content-Type: image/png` | 200 |
| `upload_binary` | `name=blob.bin`, 17 unknown bytes, `Content-Type: application/octet-stream` | 200 |
| `upload_extensionless` | `name=paste`, body `hello paste\n`, `Content-Type: text/plain` | 200 |
| `oversize_upload` | `name=big.bin`, `Content-Length: 1048577`, no body | 413 |
| `upload_missing_name` | the PNG without a `name` parameter | 400 |
| `upload_missing_data` | `name=empty.txt` with an empty body | 400 |
| `upload_unknown_card` | `card_id=1700000000000000999`, `name=shot.png` | 400 |
| `upload_cross_origin` | the valid PNG upload with `Origin: http://evil.example` | 403 |

Uploads run **last**, after the links: they write no card row, so the earlier
groups' final state is untouched. The body is the raw file — the route reads
`Content-Length` bytes and parses no JSON — so each case carries its own
`Content-Type` and never a JSON payload. The three real uploads exercise the
three ways a type is decided: a real PNG by its suffix (`image/png`), an unknown
binary by the magic-byte fallback (`application/octet-stream`), and an
extensionless paste whose type comes from `Content-Type` (the route appends the
guessed suffix, so it is stored as `paste.txt` with `text/plain`).

The harness pins the size cap at 1 MiB on both sides — `runtime.MAX_ATTACHMENT_BYTES`
in-process for Python (saved and restored around the run, like the other runtime
globals) and `BELPHEGOR_MAX_ATTACHMENT_MB=1` in `belphegord`'s env — so the
oversize case stays cheap. It sends only the declared `Content-Length`, one byte
over the cap, and no body: the route rejects on the declared length before it
reads anything, and a real 1 MiB body would make the client abort with a broken
pipe once the server answers first. Both sides must still answer 413 `attachment
exceeds the maximum allowed size (1048576 bytes)` and store nothing. A Rust port
that ignores the knob would read the body and answer differently, which is a
DIFF by design.

The response body is compared with only the minted `attachment.id` masked as
`<id>` and that same id masked inside `attachment.url`; `name`, `is_image` and
`size_bytes` stay exact, so a wrong sanitized name, a wrong image
classification or a wrong stored size is a DIFF.

After every case it diffs two tables and prints them as `attachments_rows` and
`attachment_files_rows`. `attachments` is the whole table ordered by
`card_id`/`name` with `id`, `url` (the id it carries), `storage_path` (per run,
a temp path) and `created_at` masked, while `card_id`, `name`, `kind`,
`mime_type` and `size_bytes` stay exact — the fixture's own `note.txt` row is in
both clones and must stay untouched. `attachment_files` is the files under each
backend's attachments directory (`<db dir>/attachments`, the default both sides
resolve), read as id-free evidence: the payload's `sha256`, the file `mode` and
a `layout` flag that is true only when the file sits exactly one directory deep
under the attachments dir and is named after its own two-character prefix
(`<id[:2]>/<id>`). Because the scan is a table, it is diffed after every case
and included in the no-write probes, so a refused upload that still drops a
file is a DIFF.

The group ends with `attachment_layout`, the one check the side-by-side diff
cannot make: each backend must have stored exactly the three uploaded payloads
(by `sha256`), each mode `0600`, each in the `<id[:2]>/<id>` layout. The five
refusals and the cross-origin probe are the no-write cases: no row and no file.

Exit codes: 0 clean, 1 any diff, 2 setup failure (no cargo, no binary, server
not ready within 10 s). Servers and the temp tree are always torn down.
The Rust endpoints are written by separate changes; while a route is missing the
harness reports `404` diffs for that group by design: a missing label route
leaves `labels_rows`/`card_labels_rows` diffed while `label_cards_rows` still
passes (nothing was written), a missing link route leaves its ten cases plus
`card_links_rows` diffed, and a missing upload route leaves its eight cases,
`attachments_rows`, `attachment_files_rows` and `attachment_layout` diffed
(Python stored three files, the missing route none). The malformed-JSON case
compares the parser's error text as answered, so a `serde_json` wording
different from Python's `json` wording is a real DIFF (only ids and timestamps
are masked, never messages); `rust/README.md` lists the malformed families whose
wording still differs. The matching test is gated like the read replay:
`BELPHEGOR_RUST_PARITY=1 python3 -m unittest discover -s tests -p
'test_parity_harness.py' -v`.

## Attachment GET parity
`tools/parity/attachment_parity.py` proves `GET /api/kanban/attachment` answers
alike on both backends, with no goldens: it seeds the fixture
(`capture_goldens.build_fixture`), clones its SQLite file once per backend with
SQLite's backup API, uploads a pinned set of real payloads **through the Python
upload route** (PNG, PDF, text, HTML, XHTML, SVG, JSON, CSV, two unknown binaries,
the em-dash/quote filenames and a 200_005-character JSON), then copies every
stored file into the Rust side and rewrites that side's `storage_path`, so both
serve the same ids from their own attachments directory and nothing needs
masking. It also seeds the rows an upload cannot create — a charset-typed text
file, an empty file, a `kind='link'` row, a missing file, and one row/file over
the pinned 1 MiB cap — into both clones, starts the real Python handler
in-process, and runs `belphegord` on the same data (`check_rust.server_env`, cap
`BELPHEGOR_MAX_ATTACHMENT_MB=1`).
49 cases go to both: the default group per type, the `download=1` group, the flag
spellings (`true`/`yes`/`on`, `0`/`false`/`no`/`off`, legacy `inline=1`),
empty/traversal/unknown ids, the wrong kind, the missing file, both caps, a
whitespace-padded id, and HEAD/PUT/DELETE/OPTIONS. For each case it compares the
status, the download contract header subset (`Content-Type`,
`Content-Length`, `Content-Disposition`, `Content-Security-Policy`,
`X-Content-Type-Options`, `Cache-Control`; missing vs present counts) and the raw
body bytes. Ids are mirrored and stay exact, so they are part of the contract;
only the per-run temp root is masked (`<tmp>`) wherever a body or header leaks it.
The header subset is skipped for the four method cases only when both sides are a
bodyless `404`, because Python sends no `Content-Length` there while hyper frames
the empty body as `0`.
`python3 tools/parity/attachment_parity.py` (or `--no-build`, `--verbose`)
prints `OK <case>`/`DIFF <case>` and ends with
`attachment parity: 49/49 requests OK`; exit 0 clean, 1 any diff, 2 setup
failure (no cargo, no binary, server not ready, failed upload). `--python-only`
starts no Rust side and pins every Python status plus mask idempotence, which is
how the fixture is checked while the route is missing. **POST is excluded** from
the method cases: Python hands an unmatched `POST` to the webhook catch-all, while
`belphegord` answers the bare `404` until the webhook is ported, so comparing it
would make a correct Rust implementation a DIFF. The matching test is gated the
same way: `BELPHEGOR_RUST_PARITY=1 python3 -m unittest discover -s tests -p
'test_parity_harness.py' -v`.

## Overview filesystem parity
`tools/parity/overview_parity.py` proves `GET /api/tasks` and `GET /api/logs`
answer alike on both backends over **one** seeded temp tree (no goldens, no
board rows): `state/logs/` with `ses_alpha.jsonl` (3 lines), `ses_beta.jsonl`
(one long line), `ses_gamma.jsonl` (1205 lines), an ignored `notes.txt` and an
ignored `nested/ses_nested.jsonl`, plus three links — `link.jsonl` to a log
inside the dir (listed and readable as `link`), `escape.jsonl` to a file outside
the dir (listed, because `p.is_file()` follows, but refused when read) and a
dangling `dl.jsonl`; `tasks/` with `repo-task-a-wip/` (a file plus
`sub/b.txt`), `task-b/c.bin`, an empty dir, a plain `plain.txt` at the root, a
symlinked dir and a symlinked file.
`python3 tools/parity/overview_parity.py` (or `--no-build` to reuse
`rust/target/debug/belphegord`; `--verbose` streams the server output) starts the
real Python handler in-process over that tree (`runtime.STATE_ROOT`/`LOGS_DIR`/
`TASKS_ROOT`) and `belphegord` with `BELPHEGOR_STATE_ROOT`/`BELPHEGOR_TASKS_ROOT`
plus the usual isolation (`check_rust.server_env`: scrubbed `HOME`, missing
config, pinned board DB; static stays the repo `console/static` on both sides).
Fifteen requests go to both: `/api/tasks` and `?force=1`, `/api/logs`, a known log,
`tail=2`, `tail=0` (clamps to 1), `tail=99999` (clamps to 1000), a long log with
no `tail` and with `tail=nope` (both default to 200), the inside link (200), the
escape link and the dangling link (400 each), a missing id (404), `../etc/passwd`
(400) and `bad/name` (400). The Python status must match that table, so both
sides agreeing on a wrong status is not parity.
Only `overview_parity.normalize` masks: the seeded roots (`<tmp>`), every
`mtime` (`<mtime>`) and stray absolute paths (`<path>`); sizes, counts, names,
line contents and ordering compare exactly. Each case prints `OK <request>` or
`DIFF <request>` plus its diff lines; exit 0 clean, 1 any diff, 2 setup failure
(no cargo, no binary, server not ready). `--python-only` starts no Rust side: it
pins every Python status and proves the mask erases the seeded root, which is
how the fixture and normalizer are verified while the Rust routes are still
missing (until they land, the comparison reports `DIFF` for both endpoint
groups by design). The matching tests are gated the same way:
`BELPHEGOR_RUST_PARITY=1 python3 -m unittest discover -s tests -p
'test_parity_harness.py' -v`.

## Delete parity
`tools/parity/delete_parity.py` proves `POST /api/kanban/delete` and its
artifact purge behave identically: HTTP answer, all remaining SQLite rows, and
the resulting files under each side's `state_root`, `tasks_root` and attachments
directory. `python3 tools/parity/delete_parity.py` (or `--no-build` to reuse
`rust/target/debug/belphegord`; `--verbose` streams the server's output).
It seeds the read fixture plus one target card, user comment and attachment
through the real Python provider, closes it, and clones the DB twice with
SQLite's backup API (`python/board.sqlite3` and `rust/board.sqlite3`). Each clone
gets its own attachments directory copy and its `attachments.storage_path` is
rewritten to point at that side's copy, so deleting one side can never unlink
the other's file. Both sides then get the same bridge-side artifacts:
`state/reports/<cid>_latest.json`, `state/reports/<cid>.prs.json` and an
unrelated report; `state/verification/<cid>.json` and an unrelated receipt;
`state/prompt-overrides.json` with the target card's extra, another card's extra
and a unit override; a finished run journal
`state/runs/<slug>/<session>/events.jsonl` for the target and an unrelated card;
task dirs `<repo>-task-<cid>-wip` and `task-<cid>-slug` plus an unrelated dir;
and the session log `state/logs/ses_keep.jsonl`, which must survive. The target
and unrelated attachments are written in the same `<id[:2]>/<id>` layout with
`0600` files and `0700` dirs.
The real Python handler runs in-process over the Python copy (runtime globals
`REPORTS_DIR`, `VERIFICATION_DIR`, `STATE_ROOT`, `LOGS_DIR`, `TASKS_ROOT`,
`BOARD`, and the prompt-store env keys), and `belphegord` starts over the Rust
copy on a free port with the `check_rust.server_env` whitelist plus
`BELPHEGOR_BOARD_ATTACHMENTS`, `BELPHEGOR_STATE_ROOT`,
`BELPHEGOR_TASKS_ROOT` and `BELPHEGOR_PROMPTS_FILE`.

| case | body | Python status |
|------|------|---------------|
| `missing_card_id` | `{}` | 400 `card_id is required` |
| `invalid_card_id` | `{"card_id": "bad/id"}` | 400 `invalid card_id` |
| `unknown_card` | `{"card_id": "1700000000000000999"}` | 404 `card 1700000000000000999 not found` |
| `cross_origin` | the target card with `Origin: http://evil.example` | 403 `cross-origin writes are not allowed` |
| `chunked_no_length` | the target card, chunked over a raw socket, no `Content-Length` | 400 `card_id is required` |
| `delete_card` | `{"card_id": <target card>}` | 200 `{"ok": true, "card_id": <target card>, "deleted": true}` |

The first five cases are no-write probes: before and after each one, every
SQLite table and all three relative file trees must be identical on each side.
`chunked_no_length` is the same framing contract as the write harness: Python
reads only a declared `Content-Length`, sees an empty body and rejects the
missing `card_id`; Rust must not read the chunked stream. The success case runs
last, its response status and normalized JSON body are diffed (the success body
is pinned exactly), then the harness compares `tables_after_delete` (every
non-internal SQLite table, count and normalized rows, ordered by rowid),
`state_tree_after_delete`, `tasks_tree_after_delete` and
`attachments_tree_after_delete` (full relative trees with dirs, file modes,
sizes and sha256s). Side-specific absolute roots in DB rows (the attachments
`storage_path`) are masked as `<root>`; relative file paths and all other values
compare exactly. `prompt_store` checks the parsed store content and `0600` mode
(`<card>_*` target extras gone, other card extra and override kept); and
`delete_invariants` independently checks both sides against their pre-delete
snapshot: target card/comment/attachment rows and card-owned report, receipt,
journal, task-dir and attachment files are gone, while the session log,
unrelated reports/receipts/journals/task dir, other card data and the unrelated
attachment remain unchanged. `initial_state` is diffed before any request.
The 409 live-run case is a documented gap: Rust liveness lands in Phase 3, so
this harness does not fake an active run and leaves that refusal to the liveness
parity work. `--python-only` starts no Rust side and pins every Python status
plus the no-write and post-delete invariants as a standalone fixture self-check
(no Rust build needed). Exit codes: 0 clean, 1
any diff, 2 setup failure (cargo, binary, server not ready, fixture). The
matching test is gated the same way:
`BELPHEGOR_RUST_PARITY=1 python3 -m unittest discover -s tests -p
'test_parity_harness.py' -v`.

## Settings write parity
`tools/parity/settings_write_parity.py` proves `POST /api/settings` (and the
following settings GET) behaves alike: HTTP status/body/key order, the resulting
`config.toml` bytes (temp root masked), the config file and parent-dir modes,
and no-write guarantees for every rejection. `python3
tools/parity/settings_write_parity.py` (or `--no-build` to reuse
`rust/target/debug/belphegord`; `--python-only` self-checks the fixture).
Each scenario seeds identical temp trees for the in-process Python handler and
`belphegord` (missing config, scrubbed `HOME`, `BELPHEGOR_CONFIG_FILE`,
`BELPHEGOR_ENV_FILE`), sends the same requests in order, then diffs status, the
exact JSON body/key order and the rewritten config bytes/modes after every case;
rejections are marked `no_write` and must leave each side's tree byte-identical.
55 requests cover an existing annotated config (update an existing key, insert
a missing key, append a missing section, no-op same-value update, restart
true/false/truthy, a GET after writes), a CRLF file (no-op/rejected keeps CRLF,
a changing write rewrites LF), the full validation matrix (unknown/secret/
read-only, single-line, select/bool/int/float/url/path/list/json/model rules
(including an empty bool, which normalizes to `0`/`false`),
bounds, malformed JSON, wrong request shapes), and a missing config seeded from
schema defaults plus the legacy env file (known settings and secrets included,
`[extra]` copied, retired `PLANKA_*` dropped, malformed known values skipped),
ending with a refreshed GET. `settings write parity: 55/55 requests OK`.

## Prompts parity
`tools/parity/prompts_parity.py` proves `GET /api/prompts`, `POST /api/prompts`,
`POST /api/prompts/reset` and `POST /api/prompts/card` answer alike and write the
identical override store. `python3 tools/parity/prompts_parity.py` (or
`--no-build`; `--python-only` self-checks the fixture) runs one stateful sequence
against both backends over separate fresh temp trees (`BELPHEGOR_STATE_ROOT`
isolated), comparing status, parsed JSON, key order and raw body after every
case, then the store file's existence, exact bytes, `0600` mode and absence of
leftover `.tmp` files. 39 cases cover the default GET, save/replace/reset one
unit, reset all (leaving card extras), exact `all is true` handling (a string
`"true"` falls through to the id gate), per-card save/order/blank-delete,
unknown units and placeholders, unit/card/store byte caps, bad JSON, non-object
and empty bodies, and the 1 MiB `_read_json_body` cap. `prompts parity: 39/39
cases OK`.

## Prompt preview parity
`tools/parity/prompt_preview_parity.py` proves `GET /api/prompts` and
`GET /api/prompts/preview` answer alike on Python and Rust over one shared
temp tree per scenario (no goldens): the fixed-id board fixture from
`capture_goldens.build_fixture`, `state/prompt-overrides.json` with a
`system.identity` override (`{{task_id}}`) and two per-card extras in
non-sorted order, and a seeded git repo under `repos/parity` so the approved
card previews a worktree with `system.repo_summary`. The first card carries
`access:gh` plus legacy labels (`direct`, `worktree`, `scratch`), an old user
comment, a bot comment and a new pending user comment; the approved card has a
fixed `run.started` `kind: "implement"` journal under
`state/runs/<slug>/ses_parity/events.jsonl`. Scenarios: `opencode` and `claude`
(agent provider wrapper) with the seeded store, and `corrupt_store` with
invalid JSON falling back to defaults.
Eight requests run per scenario (24 total): `GET /api/prompts` at the start
and as a repeat, preview of the plan-turn card, preview of the approved-plan
card, synthetic preview with no/blank `card_id`, an invalid id
(`bad id` -> 400 `invalid task id`) and a missing id (400 `card <id> not found`).
Both backends get the same config, `BELPHEGOR_PROMPTS_FILE`,
`STATE_ROOT`/`TASKS_ROOT`/`REPOS_ROOT`, board DB and env; only ISO timestamps
are masked (`<timestamp>`) in parsed strings and raw bodies, while paths, ids,
build/version and temp roots stay exact and compare byte-for-byte. For each
case the harness diffs status, `Content-Type` and `Cache-Control`, parsed JSON
with ordered keys, and the masked raw body; Python statuses/payload shapes
(24 units, preview key order, synthetic warning, 400 messages) are pinned.
`python3 tools/parity/prompt_preview_parity.py` (or `--no-build`, `--verbose`) prints
`OK <case>`/`DIFF <case>` and ends with
`prompt preview parity: 24/24 requests OK`; exit 0 clean, 1 any diff, 2 setup failure.
`--python-only` starts no Rust side, pins every Python status/shape and checks
timestamp-mask idempotence, ending
`prompt preview parity: 24/24 requests OK (python-only)`.
The matching test is gated the same way:
`BELPHEGOR_RUST_PARITY=1 python3 -m unittest discover -s tests -p
'test_parity_harness.py' -v`.

## Maintenance parity
`tools/parity/maintenance_parity.py` proves `POST /api/boards`,
`POST /api/service` and `POST /api/tasks/delete` behave alike: status, normalized
JSON body, key order, the full normalized SQLite rows, and the task/repo/outside
file trees after every case. `python3 tools/parity/maintenance_parity.py` (or
`--no-build`, `--python-only`, `--verbose`) gives each side an isolated temp
tree (cloned DB, `repos/`, `tasks/`, `state/`, `outside-dir/`, equal path
lengths) with `belphegord` started using `BELPHEGOR_TASKS_ROOT` /
`BELPHEGOR_REPOS_ROOT` / `BELPHEGOR_PUBLIC_URL` / `BELPHEGOR_TRIGGER_LABEL` and
the missing config. Git pointer files (`.git`) embed the side's temp root, so
`walk_tree` masks each side's root before hashing file bytes; otherwise the two
seeded task trees could never compare equal. 33 checks cover boards (scratch
creation with name trim/lower, worktree init+commit, local clone, duplicate,
existing repo dir in both modes, bad mode/name, bad local git path and non-repo
dir, non-string truthy `git_url`, non-object body), service (`restart`/`stop`
with case/whitespace, bad action, empty/missing/null/list bodies, malformed
JSON; Python's shutdown flags are reset after every request and Rust never
shuts down), and tasks delete (single size accounting, all, repeated all, not
found, invalid names/traversal, symlink escape, file target, git worktree
mainrepo prune). The two active-run refusals (single conflict and delete-all
with sorted active ids) are Python-only checks: the Rust binary's active map is
empty until the runner slice wires jobs, so they are not sent to it.
`maintenance parity: 33/33 checks OK`.

## Signed reports parity (Phase 4a)
`tools/parity/signed_reports_parity.py` proves the signed-link pages and report
APIs behave identically on Python and `belphegord`: `/access`, `/proceed`,
`/setup`, `/report` (GET/POST) and `/api/kanban/report` / `/api/kanban/access`
(GET/POST). It seeds one fixed fixture (cloned SQLite DB per side, shared
reports dir with rich markdown/questions/attachments/PR sidecar/access-request
comments, fixed WEBHOOK_SECRET and approval base, seeded repo/workdir/custom
repo paths, session and intake cards) and compares status, the
`Content-Type`/`Content-Length`/`Cache-Control` header subset, and raw body
bytes/JSON key order; every POST also diffs normalized SQLite rows (cards,
comments, labels, card_labels, attachments) with generated ids/timestamps
masked. `--python-only` starts no Rust side and pins every Python status/body
shape plus mask idempotence (`signed reports parity: 66/66 cases OK
(python-only)`). Default mode adds Python-generated link acceptance/tamper
checks against Rust, verifies Rust's `/api/kanban/report` URL with Python's
`report.verify_report_sig`, and runs `cargo test --test signed_crypto` when
`rust/tests/signed_crypto.rs` exists (checking the embedded Python vectors;
skips cleanly if the file is absent). Default comparison prints
`signed reports parity: 68/68 cases OK`; `--python-only` prints
`signed reports parity: 66/66 cases OK (python-only)`. Exit 0 clean, 1 diff,
2 setup failure.
